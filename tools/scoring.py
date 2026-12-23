#!/usr/bin/env python3
"""Deterministic lot scoring CLI (D / R / V for Georgia import) for AmberFoundry/auctioneer.

Subcommands:
  plan     Discover active MERGED + OPEN lots and list missing D/R/V inputs.
  build    Compute D, non-tech gates + R, and Georgia V (landed cost / equity / b_max), render report.
  calc-v   Standalone Georgia landed-cost, customs, equity, and b_max calculator.
  publish  Update state/lot_scoring.json + MERGED cards on main, OPEN cards in lot/<lot_id> worktrees,
           and non-destructively upsert the scoring block inside the single PR comment.
  audit    Validate rules/scoring.yaml math invariants, profile alignment, and state/lot_scoring.json.

Exit codes:
  0  Success
  1  Configuration, argument, or runtime error
  5  Audit found policy or data errors
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import re
import subprocess
import sys
import tempfile
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT_DEFAULT = SCRIPT_DIR.parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from mini_yaml import load_yaml_file  # noqa: E402
import monitor as mon  # noqa: E402
import history as hist  # noqa: E402

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_AUDIT_FAIL = 5

LOT_ID_RE = re.compile(r"^[01]-\d+$")
VIN_RE = re.compile(r"^[A-HJ-NPR-Z0-9]{17}$")
STATE_CODE_RE = re.compile(r"\(([A-Z]{2})\)")

SCORING_COMMENT_START = "<!-- auctioneer-scoring-summary:start -->"
SCORING_COMMENT_END = "<!-- auctioneer-scoring-summary:end -->"
CARD_SCORING_SUMMARY_START = "<!-- scoring:summary:start -->"
CARD_SCORING_SUMMARY_END = "<!-- scoring:summary:end -->"
CARD_SCORING_DETAIL_START = "<!-- scoring:detail:start -->"
CARD_SCORING_DETAIL_END = "<!-- scoring:detail:end -->"
CARD_SCORING_QUESTIONS_START = "<!-- scoring:questions:start -->"
CARD_SCORING_QUESTIONS_END = "<!-- scoring:questions:end -->"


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
# 1. Desirability Score (D)
# ---------------------------------------------------------------------------

def compute_s_mileage(mileage_k: float | None, v_max: float = 75.0, p: float = 3.0) -> float | None:
    """Cubic (power) mileage score on [0, v_max]. Never extrapolates outside range."""
    if mileage_k is None or v_max <= 0 or p <= 1.0:
        return None
    v = float(mileage_k)
    if v < 0.0 or v > float(v_max):
        return None
    return 100.0 * (1.0 - ((v / float(v_max)) ** float(p)))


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
        dec = mon.decode_vin(vin, model_rules)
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
        if trim_out is None and source != "vin":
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


def compute_desirability(
    profile: dict[str, Any],
    year: int | None,
    trim: str | None,
    engine: str | None,
    mileage_k: float | None,
    confirmed_packages: list[str] | None = None,
) -> dict[str, Any]:
    """Compute exact D or provisional [D_min, D_max] interval when active criteria are missing."""
    weights_raw = profile.get("weights") or {}
    weights = {k: float(v) for k, v in weights_raw.items() if float(v) > 0.0}
    w_sum = sum(weights.values())
    if w_sum <= 0.0:
        raise ValueError(f"Profile {profile.get('search_id')} has non-positive weight sum")

    mileage_cfg = profile.get("mileage") or {}
    v_max = float(mileage_cfg.get("v_max", 75.0))
    p = float(mileage_cfg.get("p", 3.0))

    scores: dict[str, float | None] = {}
    missing: list[str] = []
    package_applied: list[dict[str, Any]] = []

    # s_trim (trim x MY + confirmed Window Sticker packages)
    s_trim: float | None = None
    base_trim_score: float | None = None
    if trim and year is not None:
        t_map = (profile.get("trim_by_year") or {}).get(trim)
        if isinstance(t_map, dict):
            raw_val = t_map.get(str(year))
            if raw_val is None:
                raw_val = t_map.get(year)
            if raw_val is not None:
                base_trim_score = float(raw_val)
                s_trim = base_trim_score
                if confirmed_packages:
                    opt_cfg = (profile.get("option_bonuses") or {}).get(trim) or {}
                    pkg_map = opt_cfg.get("packages") or {}
                    cap = float(opt_cfg.get("max_trim_score", 100.0))
                    for pkg in confirmed_packages:
                        pk = str(pkg).strip().lower()
                        if pk in pkg_map:
                            bonus = float(pkg_map[pk])
                            s_trim = min(cap, s_trim + bonus)
                            package_applied.append({"package": pk, "bonus": bonus})
    scores["trim"] = s_trim

    # s_mileage
    scores["mileage"] = compute_s_mileage(mileage_k, v_max=v_max, p=p)

    # s_engine
    s_engine: float | None = None
    if engine:
        eng_map = profile.get("engine_scores") or {}
        if engine in eng_map:
            s_engine = float(eng_map[engine])
    scores["engine"] = s_engine

    # s_year (optional, 0 weight for current single-generation profiles)
    s_year: float | None = None
    if year is not None:
        yr_map = profile.get("year_scores") or {}
        raw_y = yr_map.get(str(year)) if isinstance(yr_map, dict) else None
        if raw_y is None and isinstance(yr_map, dict):
            raw_y = yr_map.get(year)
        if raw_y is not None:
            s_year = float(raw_y)
    scores["year"] = s_year

    for crit in weights:
        if scores.get(crit) is None:
            missing.append(crit)

    if not missing:
        d_raw = sum(weights[c] * float(scores[c]) for c in weights) / w_sum
        return {
            "d_raw": round(d_raw, 6),
            "d_display": round(d_raw, 1),
            "d_min": round(d_raw, 1),
            "d_max": round(d_raw, 1),
            "provisional": False,
            "missing": [],
            "weights": weights,
            "components": {
                "trim": round(s_trim, 1) if s_trim is not None else None,
                "trim_base": round(base_trim_score, 1) if base_trim_score is not None else None,
                "mileage": round(scores["mileage"], 1) if scores["mileage"] is not None else None,
                "mileage_raw": round(scores["mileage"], 6) if scores["mileage"] is not None else None,
                "engine": round(s_engine, 1) if s_engine is not None else None,
                "year": round(s_year, 1) if s_year is not None else None,
            },
            "confirmed_packages_applied": package_applied,
        }

    # Provisional interval: substitute 0 for lower bound and 100 for upper bound on missing active criteria
    d_min_raw = sum(weights[c] * (0.0 if scores.get(c) is None else float(scores[c])) for c in weights) / w_sum
    d_max_raw = sum(weights[c] * (100.0 if scores.get(c) is None else float(scores[c])) for c in weights) / w_sum
    return {
        "d_raw": None,
        "d_display": None,
        "d_min": round(d_min_raw, 1),
        "d_max": round(d_max_raw, 1),
        "provisional": True,
        "missing": missing,
        "weights": weights,
        "components": {
            "trim": round(s_trim, 1) if s_trim is not None else None,
            "trim_base": round(base_trim_score, 1) if base_trim_score is not None else None,
            "mileage": round(scores["mileage"], 1) if scores["mileage"] is not None else None,
            "mileage_raw": round(scores["mileage"], 6) if scores["mileage"] is not None else None,
            "engine": round(s_engine, 1) if s_engine is not None else None,
            "year": round(s_year, 1) if s_year is not None else None,
        },
        "confirmed_packages_applied": package_applied,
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
        sale_doc_clean = re.sub(r"\s*\([^)]+\)\s*$", "", sale_doc).strip()
        doc_cls = mon.classify_sale_doc(sale_doc_clean, common_rules)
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
            gates.append({
                "code": "my2021_manufacture_year_unverified",
                "severity": "blocking_check",
                "message": (
                    f"MY{my} на границе 6-летнего порога растаможки Грузии в {declaration_year} г.: "
                    "проверить год производства на шильдике в проёме двери (`2020` → возраст 7 лет, акциз ×3, ~+$2 300!)."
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
) -> dict[str, Any]:
    """Compute US inland + ocean container (SUV) + Batumi/Poti port unloading + optional insurance."""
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
        "transit_days": [30, 45],
    }

    inland = float(route["inland_usd"]) if override_inland_usd is None else float(override_inland_usd)
    ocean = float(port_cfg["ocean_suv_usd"]) if override_ocean_usd is None else float(override_ocean_usd)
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
        "inland_usd": round(inland, 2),
        "inland_source": "bidcars_override" if override_inland_usd is not None else "state_reference",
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
    v_limit = _parse_float_or_none(vi.get("v_limit_usd"))

    # Scenarios & b_max when repair + market (or v_limit) are known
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

        # Solve b_max for target discounts and optional V_limit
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
        if v_limit is not None and v_limit > 0:
            targets_map["v_limit"] = solve_b_max(
                target_total_usd=v_limit,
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
        "v_limit_usd": v_limit,
        "scenarios": scenarios,
        "b_max": b_max_targets,
    }


# ---------------------------------------------------------------------------
# Lot Discovery & Enrichment (reusing history + monitor caches)
# ---------------------------------------------------------------------------

def _enrich_discovered_lots(
    repo_root: Path,
    scoring_cfg: dict[str, Any],
    offline: bool = False,
    include_sold: bool = False,
    search_filter: str | None = None,
    lots_filter: set[str] | None = None,
    only_merged: bool = False,
    only_open: bool = False,
) -> list[dict[str, Any]]:
    discovered = hist.discover_target_lots(repo_root, offline=offline)
    snaps = _load_latest_snapshots_by_lot(repo_root)
    facts_state = load_json_state(repo_root / "state" / "lot_facts.json", {"lots": {}})
    facts_map = facts_state.get("lots") or {}
    hist_state = load_json_state(repo_root / "state" / "lot_history.json", {"vehicles": {}})
    hist_vehicles = hist_state.get("vehicles") or {}
    model_rules_cache = _load_model_rules_cache(repo_root, scoring_cfg)
    profiles = scoring_cfg.get("profiles") or {}

    enriched: list[dict[str, Any]] = []
    for lot in discovered:
        lid = lot["lot_id"]
        vin = (lot.get("vin") or "").upper() or None
        search_id = lot.get("search")
        if search_filter and search_id != search_filter:
            continue
        if only_merged and lot.get("pr_state") != "MERGED":
            continue
        if only_open and lot.get("pr_state") != "OPEN":
            continue
        if lots_filter and (lid not in lots_filter and (not vin or vin not in lots_filter)):
            continue

        h_entry = hist_vehicles.get(vin) if vin else None
        is_sold = (
            lot.get("status") == "sold"
            or "sold" in (lot.get("labels") or [])
            or bool((h_entry or {}).get("sold_confirmed"))
        )
        if is_sold and not include_sold and not lots_filter:
            continue

        snap = snaps.get(lid) or {}
        fact = facts_map.get(lid) or {}

        # Read frontmatter from card if mileage_k missing in snap
        card_fm: dict[str, Any] = {}
        card_rel = lot.get("card_path")
        if card_rel:
            p_main = repo_root / card_rel
            if p_main.exists():
                card_fm = hist.parse_card_frontmatter(p_main.read_text(encoding="utf-8", errors="replace"))
            elif lot.get("branch"):
                for ref in (f"origin/{lot['branch']}", lot["branch"]):
                    sh = hist._run_git(repo_root, ["show", f"{ref}:{card_rel}"])
                    if sh.returncode == 0:
                        card_fm = hist.parse_card_frontmatter(sh.stdout)
                        break

        mileage_k = _parse_float_or_none(snap.get("mileage_k") or card_fm.get("mileage_k"))
        year = _parse_int_or_none(lot.get("year") or snap.get("year") or card_fm.get("year"))
        profile = profiles.get(search_id)
        model_rules = model_rules_cache.get(search_id)
        te = (
            extract_trim_and_engine(vin, lot.get("trim") or snap.get("trim"), model_rules, profile)
            if profile
            else {"trim": None, "engine": None, "source": "no_profile", "notes": []}
        )

        # Merge live price facts: lot_history takes priority over snapshot
        h_cur = (h_entry or {}).get("current_resolved") or {}
        live_prices = {
            "current_bid_usd": h_cur.get("current_bid_usd") if h_cur.get("current_bid_usd") is not None else _parse_float_or_none(snap.get("current_bid_usd")),
            "seller_reserve_usd": h_cur.get("seller_reserve_usd") if h_cur.get("seller_reserve_usd") is not None else (h_entry or {}).get("seller_reserve_usd"),
            "buy_now_usd": h_cur.get("buy_now_usd") if h_cur.get("buy_now_usd") is not None else _parse_float_or_none(snap.get("buy_now_usd")),
            "sale_type": h_cur.get("sale_type") or (h_entry or {}).get("sale_type"),
            "rounds_count": h_cur.get("rounds_count") if h_cur.get("rounds_count") is not None else len((h_entry or {}).get("rounds") or []),
            "history_checked_at": (h_entry or {}).get("last_checked_at"),
        }

        enriched.append({
            **lot,
            "vin": vin,
            "year": year,
            "mileage_k": mileage_k,
            "canonical_trim": te["trim"],
            "canonical_engine": te["engine"],
            "trim_engine_source": te["source"],
            "trim_engine_notes": te["notes"],
            "location": snap.get("location") or None,
            "damage": snap.get("damage") or None,
            "vehicle_status": snap.get("status") or None,
            "sale_doc": fact.get("sale_doc") or snap.get("sale_doc") or card_fm.get("sale_doc"),
            "export_ok": fact.get("export_ok") if fact.get("export_ok") is not None else (snap.get("export_ok") or card_fm.get("export_ok")),
            "seller_status": fact.get("seller_status") or snap.get("seller_status") or card_fm.get("seller_status"),
            "fact": fact,
            "live_prices": live_prices,
            "is_sold": is_sold,
        })

    return enriched


# ---------------------------------------------------------------------------
# Rendering (Chat Markdown, Card HTML Markers, Non-Destructive PR Comment)
# ---------------------------------------------------------------------------

def render_card_sections(item: dict[str, Any], scored_at: str) -> dict[str, str]:
    d = item["desirability"]
    r = item["restoration_risk"]
    v = item["value_assessment"]

    if d["provisional"]:
        d_str = f"`{d['d_min']:.1f}–{d['d_max']:.1f}` (`provisional`, нет: {', '.join(d['missing'])})"
    else:
        d_str = f"**`{d['d_display']:.1f}`**"

    if r["provisional"]:
        r_str = f"`{r['r_min']:.1f}–{r['r_max']:.1f}` (`provisional`)" if r["evaluated"] else "`не оценён (0–100)`"
    else:
        r_str = f"**`{r['r_display']:.1f}`**"

    v_parts: list[str] = []
    if v.get("landed_before_repair_usd") is not None:
        v_parts.append(f"до ремонта ({v['reference_bid_label']} {_fmt_usd(v['reference_bid_usd'])}): `{_fmt_usd(v['landed_before_repair_usd'])}`")
    if "expected" in (v.get("scenarios") or {}):
        sc_e = v["scenarios"]["expected"]
        eq_s = f", выгода `{_fmt_signed_usd(sc_e.get('equity_usd'))}` (`{sc_e.get('discount_pct')}%`)" if sc_e.get("equity_usd") is not None else ""
        v_parts.append(f"all-in (ожид.): `{_fmt_usd(sc_e.get('total_cost_at_ref_bid_usd'))}`{eq_s}")
    if not v_parts:
        v_parts.append(f"логистика `{_fmt_usd(v['logistics']['total_logistics_usd'])}` + растаможка `{_fmt_usd(v['customs']['total_usd'])}`")
    v_str = "; ".join(v_parts)

    summary_md = (
        f"{CARD_SCORING_SUMMARY_START}\n"
        f"- **Скоринг ({scored_at}):** `D` = {d_str} | `R` = {r_str} | `V` (Грузия): {v_str}.\n"
        f"{CARD_SCORING_SUMMARY_END}"
    )

    # Detailed scoring section
    comp = d["components"]
    detail_lines = [
        CARD_SCORING_DETAIL_START,
        f"Расчёт на `{scored_at}` (профиль `{item['search']}`).",
        "",
        "### Desirability (`D`)",
        "",
        "| Критерий | Значение | Балл `s_i` | Вес |",
        "|---|---|---:|---:|",
        f"| Комплектация (`MY {item.get('year') or '—'}`) | `{item.get('canonical_trim') or 'unknown'}` | `{comp['trim'] if comp['trim'] is not None else 'unknown'}` | `{int(round(d['weights'].get('trim', 0)*100))}%` |",
        f"| Пробег (`v_max=75, p=3`) | `{item.get('mileage_k')}k mi` | `{comp['mileage'] if comp['mileage'] is not None else 'unknown'}` | `{int(round(d['weights'].get('mileage', 0)*100))}%` |",
    ]
    if "engine" in d["weights"]:
        detail_lines.append(
            f"| Двигатель | `{item.get('canonical_engine') or 'unknown'}` | `{comp['engine'] if comp['engine'] is not None else 'unknown'}` | `{int(round(d['weights']['engine']*100))}%` |"
        )
    detail_lines.append(f"\nИтог `D`: {d_str}.")
    if d.get("confirmed_packages_applied"):
        pkgs = ", ".join(f"`{p['package']}` (+{int(p['bonus'])})" for p in d["confirmed_packages_applied"])
        detail_lines.append(f"- Подтверждённые пакеты (Window Sticker): {pkgs}.")

    detail_lines.extend(["", "### Restoration Risk (`R`)", ""])
    if r["gates"]:
        detail_lines.append("**Гейты и флаги:**")
        for g in r["gates"]:
            detail_lines.append(f"- `[{g['severity']}]` {g['message']}")
        detail_lines.append("")
    dash = r["dashboard"]
    bmap = r["body_map"]
    detail_lines.append(
        f"- **Приборная панель:** зажигание `{dash['ignition_state']}`, "
        f"лампы: `{', '.join(dash['warnings']) if dash['warnings'] else 'не выявлены / не проверено'}`."
    )
    if bmap["evaluated"]:
        detail_lines.append(
            f"- **Карта элементов кузова:** оценено `{bmap['visible_elements']}`, "
            f"деформировано `{bmap['deformed']}`, отсутствует/разрушено `{bmap['missing_or_destroyed']}` "
            f"(тяжёлых: `{bmap['severe_ratio_pct']}%`, всего затронуто: `{bmap['any_damage_ratio_pct']}%`)."
        )
    detail_lines.extend([
        "",
        "| Узел | Балл `r_i` | Обоснование |",
        "|---|---:|---|",
    ])
    for crit, sc in r["scores"].items():
        detail_lines.append(f"| `{crit}` | `{sc['score']}` | {sc['reason']} |")
    detail_lines.append(f"\nИтог `R`: {r_str}.")

    detail_lines.extend(["", "### Value Assessment (`V`, Грузия — Батуми / Поти)", ""])
    log = v["logistics"]
    cus = v["customs"]
    detail_lines.extend([
        "| Статья | Сумма (USD) | Источник / примечание |",
        "|---|---:|---|",
        f"| Логистика США → Грузия (`{log['export_port_label']}`) | `{_fmt_usd(log['total_logistics_usd'])}` | inland `{_fmt_usd(log['inland_usd'])}` + море `{_fmt_usd(log['ocean_suv_usd'])}` + порт `{_fmt_usd(log['port_unloading_georgia_usd'])}` + страх. `{_fmt_usd(log['insurance_usd'])}` |",
        f"| Растаможка Грузии (`{cus['engine_cc']} см³`, вып. `{cus['manufacture_year']}`, декл. `{cus['declaration_year']}`) | `{_fmt_usd(cus['total_usd'])}` | `{cus['total_gel']:.0f} ₾` при `{cus['gel_per_usd']} ₾/$` (акциз `{cus['excise_rate_gel_per_cc']} ₾/см³`) |",
    ])
    if v.get("customs_2020_build_risk"):
        c20 = v["customs_2020_build_risk"]
        detail_lines.append(
            f"| *Риск выпуска `2020` у MY2021* | **`{_fmt_usd(c20['total_usd'])}`** | *`{c20['total_gel']:.0f} ₾` (`+{_fmt_usd(v['customs_2020_penalty_usd'])}` при акцизе `4.50 ₾/см³`)* |"
        )
    if v.get("reference_bid_usd") is not None and v.get("fees_at_ref_bid"):
        detail_lines.append(
            f"| Сборы аукциона + брокер при `{v['reference_bid_label']}` (`{_fmt_usd(v['reference_bid_usd'])}`) | `{_fmt_usd(v['fees_at_ref_bid']['total_fees_usd'])}` | аукцион `{_fmt_usd(v['fees_at_ref_bid']['auction_fees_usd'])}` + брокер `{_fmt_usd(v['fees_at_ref_bid']['broker_fee_usd'])}` |"
        )
        detail_lines.append(
            f"| **Итого в Грузии до ремонта** | **`{_fmt_usd(v['landed_before_repair_usd'])}`** | `bid + fees + logistics + customs` |"
        )
    if v.get("effective_market_value_usd"):
        detail_lines.append(
            f"| Рынок Грузии (`effective_market_value`) | `{_fmt_usd(v['effective_market_value_usd'])}` | tier `{v.get('market_vin_tier') or 'direct'}` ({v.get('market_source') or 'myauto.ge'}) |"
        )
    elif v.get("myauto_reference_corridor_usd"):
        lo_m, hi_m = v["myauto_reference_corridor_usd"]
        detail_lines.append(f"| Ориентир `myauto.ge` (обзорный коридор MY) | `{_fmt_usd(lo_m)} – {_fmt_usd(hi_m)}` | Требуется целевая выборка аналогов и поправка на VIN |")

    if v.get("scenarios"):
        detail_lines.append("")
        detail_lines.append("| Сценарий ремонта | Ремонт + буфер | All-in `C(b)` | Выгода к рынку | `b_max` (0% / 15% / 20%) |")
        detail_lines.append("|---|---:|---:|---:|---|")
        for sc_name in ("expected", "high"):
            if sc_name not in v["scenarios"]:
                continue
            sc = v["scenarios"][sc_name]
            bm = (v.get("b_max") or {}).get(sc_name) or {}
            bm_s = " / ".join(_fmt_usd(bm.get(k)) for k in ("parity_0pct", "discount_15pct", "discount_20pct"))
            eq_s = f"{_fmt_signed_usd(sc.get('equity_usd'))} ({sc.get('discount_pct')}%)" if sc.get("equity_usd") is not None else "—"
            detail_lines.append(
                f"| `{sc_name}` | `{_fmt_usd(sc['repair_usd'])}` + `{_fmt_usd(sc['buffer_usd'])}` | `{_fmt_usd(sc.get('total_cost_at_ref_bid_usd'))}` | {eq_s} | `{bm_s}` |"
            )

    detail_lines.append(CARD_SCORING_DETAIL_END)
    detail_md = "\n".join(detail_lines)

    # Open questions contributed by scoring
    q_lines: list[str] = []
    for g in r["gates"]:
        if g["severity"] in ("blocking_check", "warning"):
            q_lines.append(f"- `[scoring/{g['code']}]` {g['message']}")
    if d["provisional"]:
        q_lines.append(f"- `[scoring/D]` Неполные данные для `D`: отсутствует `{', '.join(d['missing'])}`.")
    if q_lines:
        q_md = f"{CARD_SCORING_QUESTIONS_START}\n" + "\n".join(q_lines) + f"\n{CARD_SCORING_QUESTIONS_END}"
    else:
        q_md = f"{CARD_SCORING_QUESTIONS_START}\n{CARD_SCORING_QUESTIONS_END}"

    pr_block_lines = [
        SCORING_COMMENT_START,
        f"### Скоринг (`{scored_at}`)",
        "",
        f"- **Desirability (`D`):** {d_str} (`{item.get('year')} {item.get('canonical_trim') or 'unknown'} {item.get('canonical_engine') or ''}`, `{item.get('mileage_k')}k mi`)",
        f"- **Restoration Risk (`R`):** {r_str} | гейтов: `{len(r['gates'])}`",
        f"- **Value (`V`, Грузия):** {v_str}",
    ]
    if v.get("customs_2020_build_risk"):
        pr_block_lines.append(
            f"- **Внимание (MY2021 таможня Грузии):** проверить год выпуска на шильдике (`2020` добавит `{_fmt_usd(v['customs_2020_penalty_usd'])}` акциза в 2027 г.)."
        )
    pr_block_lines.append(SCORING_COMMENT_END)

    return {
        "summary_md": summary_md,
        "detail_md": detail_md,
        "questions_md": q_md,
        "pr_comment_block": "\n".join(pr_block_lines),
    }


def _replace_or_insert_marker(
    text: str,
    start_m: str,
    end_m: str,
    block: str,
    heading: str,
    replace_unmarked_section: bool = False,
) -> str:
    pattern = re.compile(re.escape(start_m) + r".*?" + re.escape(end_m), re.S)
    if pattern.search(text):
        return pattern.sub(lambda _: block, text, count=1)

    h_re = re.compile(rf"(^##\s+{re.escape(heading)}\s*$)", re.M)
    m = h_re.search(text)
    if m:
        next_h = re.search(r"^##\s+", text[m.end():], re.M)
        insert_pos = m.end() + next_h.start() if next_h else len(text)
        if replace_unmarked_section:
            prefix = text[:m.end()].rstrip()
            suffix = text[insert_pos:].lstrip("\n")
            if suffix:
                return f"{prefix}\n\n{block}\n\n{suffix}"
            return f"{prefix}\n\n{block}\n"
        prefix = text[:insert_pos].rstrip()
        suffix = text[insert_pos:].lstrip("\n")
        if suffix:
            return f"{prefix}\n\n{block}\n\n{suffix}"
        return f"{prefix}\n\n{block}\n"

    # Heading absent: insert `## <heading>` before `## Открытые вопросы` or append at end
    oq = re.search(r"^##\s+Открытые вопросы\s*$", text, re.M)
    if oq and heading != "Открытые вопросы":
        prefix = text[:oq.start()].rstrip()
        suffix = text[oq.start():]
        return f"{prefix}\n\n## {heading}\n\n{block}\n\n{suffix}"
    return text.rstrip() + f"\n\n## {heading}\n\n{block}\n"


def apply_scoring_card_updates(card_text: str, rendered: dict[str, str]) -> str:
    """Update scoring markers in a lot card without touching history markers or user prose."""
    out = card_text.replace("\r\n", "\n")
    out = _replace_or_insert_marker(out, CARD_SCORING_SUMMARY_START, CARD_SCORING_SUMMARY_END, rendered["summary_md"], "Резюме")
    out = _replace_or_insert_marker(
        out, CARD_SCORING_DETAIL_START, CARD_SCORING_DETAIL_END, rendered["detail_md"], "Скоринг", replace_unmarked_section=True
    )
    out = _replace_or_insert_marker(out, CARD_SCORING_QUESTIONS_START, CARD_SCORING_QUESTIONS_END, rendered["questions_md"], "Открытые вопросы")
    if not out.endswith("\n"):
        out += "\n"
    return out


def merge_pr_comment_body(existing_body: str | None, scoring_block: str) -> str:
    """Non-destructively upsert the scoring block inside the single PR comment."""
    if not existing_body or not existing_body.strip():
        return scoring_block + "\n"
    pattern = re.compile(re.escape(SCORING_COMMENT_START) + r".*?" + re.escape(SCORING_COMMENT_END), re.S)
    if pattern.search(existing_body):
        return pattern.sub(lambda _: scoring_block, existing_body, count=1).rstrip() + "\n"
    return existing_body.rstrip() + "\n\n---\n\n" + scoring_block + "\n"


def render_chat_summary(items: list[dict[str, Any]], scored_at: str) -> str:
    by_search: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for it in items:
        by_search[it["search"]].append(it)

    lines = [
        f"### Сводка скоринга (`{scored_at}`)",
        "",
        f"Оценено активных лотов: **{len(items)}**.",
    ]

    for search_id in sorted(by_search.keys()):
        group = by_search[search_id]
        # Exact D first (descending), then provisional (descending by d_max), tie-break by lot_id
        group.sort(
            key=lambda x: (
                1 if x["desirability"]["provisional"] else 0,
                -(x["desirability"]["d_raw"] if x["desirability"]["d_raw"] is not None else x["desirability"]["d_max"]),
                x["lot_id"],
            )
        )
        lines.extend([
            "",
            f"#### `{search_id}` ({len(group)} лотов)",
            "",
            "| Лот | PR | Авто | `mi` | `D` | Гейты / `R` | Ставка / Резерв / BN | Лог.+Тамож. (Грузия) | До ремонта |",
            "|---|---|---|---:|---:|---|---|---|---|",
        ])
        for x in group:
            d = x["desirability"]
            r = x["restoration_risk"]
            v = x["value_assessment"]
            d_s = f"**{d['d_display']:.1f}**" if not d["provisional"] else f"~{d['d_min']:.1f}–{d['d_max']:.1f}"
            pr_s = f"`{x['pr_state']}`" + (f" #{x['pr_number']}" if x.get("pr_number") else "")
            car_s = f"{x.get('year') or '?'} {x.get('canonical_trim') or 'unknown'}"
            if x.get("canonical_engine") and "engine" in d["weights"]:
                car_s += f" {x['canonical_engine']}"
            lp = v["live_prices"]
            p_parts = []
            if lp.get("current_bid_usd") is not None:
                p_parts.append(f"Bid {_fmt_usd(lp['current_bid_usd'])}")
            if lp.get("seller_reserve_usd") is not None:
                p_parts.append(f"Res {_fmt_usd(lp['seller_reserve_usd'])}")
            if lp.get("buy_now_usd") is not None:
                p_parts.append(f"BN {_fmt_usd(lp['buy_now_usd'])}")
            price_s = " / ".join(p_parts) if p_parts else "—"
            log_cus = v["logistics"]["total_logistics_usd"] + v["customs"]["total_usd"]
            lc_s = _fmt_usd(log_cus)
            if v.get("customs_2020_penalty_usd"):
                lc_s += f" (+{_fmt_usd(v['customs_2020_penalty_usd'])} если 2020!)"
            landed_s = _fmt_usd(v.get("landed_before_repair_usd"))
            gate_codes = [g["code"] for g in r["gates"] if g["severity"] in ("blocking_check", "warning")]
            r_cell = f"`R={r['r_display']}`" if r["r_display"] is not None else (
                f"`{','.join(gate_codes[:2])}`" if gate_codes else "чисто (виз. R TBD)"
            )
            lines.append(
                f"| `{x['lot_id']}` | {pr_s} | {car_s} | `{int(round(x['mileage_k'])) if x.get('mileage_k') is not None else '?'}k` | {d_s} | {r_cell} | {price_s} | {lc_s} | {landed_s} |"
            )

    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# Subcommands: plan, build, calc-v, publish, audit
# ---------------------------------------------------------------------------

def _parse_lots_arg(raw: str | None) -> set[str] | None:
    if not raw:
        return None
    toks = {t.strip().upper() for t in re.split(r"[,\s]+", raw.strip()) if t.strip()}
    # Keep lot_ids exact (lowercase/digits with dash) as well as uppercase VINs
    out = set(toks)
    for t in re.split(r"[,\s]+", raw.strip()):
        if t.strip():
            out.add(t.strip())
    return out or None


def cmd_plan(args: argparse.Namespace) -> int:
    repo_root = Path(args.repo_root).resolve()
    scoring_cfg = load_scoring_config(repo_root)
    scoring_state = load_json_state(repo_root / "state" / "lot_scoring.json", empty_lot_scoring())
    stored_lots = scoring_state.get("lots") or {}
    va_cfg = scoring_cfg.get("value_assessment") or {}
    decl_yr = int(va_cfg.get("default_declaration_year", 2027))
    cliff = int((va_cfg.get("customs_georgia") or {}).get("excise_age_cliff", 6))

    lots = _enrich_discovered_lots(
        repo_root,
        scoring_cfg,
        offline=args.offline,
        include_sold=args.include_sold,
        search_filter=args.search,
        lots_filter=_parse_lots_arg(args.lots),
        only_merged=args.only_merged,
        only_open=args.only_open,
    )

    plan_items: list[dict[str, Any]] = []
    for lot in lots:
        lid = lot["lot_id"]
        prev = stored_lots.get(lid) or {}
        prev_obs = prev.get("manual_obs") or {}
        missing_inputs: list[str] = []
        if not lot.get("canonical_trim"):
            missing_inputs.append("confirm_trim_from_vin_or_sticker")
        if lot.get("year") and (decl_yr - int(lot["year"])) >= cliff and not prev_obs.get("manufacture_year"):
            missing_inputs.append("my2021_door_jamb_manufacture_year")
        if not ((prev_obs.get("restoration_risk") or {}).get("dashboard") or {}).get("ignition_state"):
            missing_inputs.append("dashboard_photo_warnings")
        if not ((prev_obs.get("restoration_risk") or {}).get("body_map")):
            missing_inputs.append("body_damage_map")
        vi = prev_obs.get("value_inputs") or {}
        if vi.get("repair_expected_usd") is None:
            missing_inputs.append("repair_estimate")
        if vi.get("effective_market_value_usd") is None and vi.get("market_asking_median_usd") is None:
            missing_inputs.append("myauto_ge_comparables")
        plan_items.append({
            "lot_id": lid,
            "vin": lot.get("vin"),
            "search": lot.get("search"),
            "pr_state": lot.get("pr_state"),
            "pr_number": lot.get("pr_number"),
            "year": lot.get("year"),
            "trim": lot.get("canonical_trim"),
            "engine": lot.get("canonical_engine"),
            "mileage_k": lot.get("mileage_k"),
            "url": lot.get("url"),
            "has_previous_scoring": bool(prev),
            "missing_inputs": missing_inputs,
        })

    out = {
        "schema_version": 1,
        "generated_at": utc_now_iso(),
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


def cmd_build(args: argparse.Namespace) -> int:
    repo_root = Path(args.repo_root).resolve()
    scoring_cfg = load_scoring_config(repo_root)
    common_rules = load_yaml_file(repo_root / "rules" / "common.yaml")
    profiles = scoring_cfg.get("profiles") or {}
    va_cfg = scoring_cfg.get("value_assessment") or {}

    state_path = repo_root / "state" / "lot_scoring.json"
    scoring_state = load_json_state(state_path, empty_lot_scoring())
    stored_lots = scoring_state.setdefault("lots", {})

    # Load optional manual/visual observations
    obs_by_lot: dict[str, dict[str, Any]] = {}
    gel_override = _parse_float_or_none(args.gel_rate)
    for obs_path in (args.obs or []):
        payload = json.loads(Path(obs_path).read_text(encoding="utf-8"))
        if gel_override is None and payload.get("gel_per_usd") is not None:
            gel_override = float(payload["gel_per_usd"])
        for entry in (payload.get("lots") or []):
            lid = str(entry.get("lot_id") or "").strip()
            if LOT_ID_RE.match(lid):
                obs_by_lot[lid] = _deep_merge_obs(obs_by_lot.get(lid, {}), entry)

    lots = _enrich_discovered_lots(
        repo_root,
        scoring_cfg,
        offline=args.offline,
        include_sold=args.include_sold,
        search_filter=args.search,
        lots_filter=_parse_lots_arg(args.lots),
        only_merged=args.only_merged,
        only_open=args.only_open,
    )

    scored_at = utc_now_iso()
    decl_yr = int(args.declaration_year) if args.declaration_year else int(va_cfg.get("default_declaration_year", 2027))
    cliff = int((va_cfg.get("customs_georgia") or {}).get("excise_age_cliff", 6))

    results: list[dict[str, Any]] = []
    skipped_no_profile: list[str] = []

    for lot in lots:
        lid = lot["lot_id"]
        search_id = lot.get("search")
        profile = profiles.get(search_id)
        if not profile:
            skipped_no_profile.append(lid)
            continue

        prev_manual = (stored_lots.get(lid) or {}).get("manual_obs") or {}
        merged_obs = _deep_merge_obs(prev_manual, obs_by_lot.get(lid, {}))

        d_res = compute_desirability(
            profile=profile,
            year=lot.get("year"),
            trim=lot.get("canonical_trim"),
            engine=lot.get("canonical_engine"),
            mileage_k=lot.get("mileage_k"),
            confirmed_packages=merged_obs.get("confirmed_packages"),
        )

        gates = extract_non_tech_gates(
            lot_meta=lot,
            fact=lot.get("fact") or {},
            common_rules=common_rules,
            profile=profile,
            obs=merged_obs,
            declaration_year=decl_yr,
            excise_age_cliff=cliff,
        )

        r_res = compute_restoration_risk(
            scoring_cfg=scoring_cfg,
            obs_rr=merged_obs.get("restoration_risk"),
            gates=gates,
        )

        raw_sd = str(lot.get("sale_doc") or "")
        doc_cls = mon.classify_sale_doc(re.sub(r"\s*\([^)]+\)\s*$", "", raw_sd).strip(), common_rules) if raw_sd else "salvage"
        v_res = compute_value_assessment(
            va_cfg=va_cfg,
            profile=profile,
            auction=str(lot.get("auction") or "Copart"),
            location=lot.get("location"),
            model_year=lot.get("year"),
            is_clean_title=(doc_cls == "clean"),
            history_prices=lot.get("live_prices"),
            value_inputs=merged_obs.get("value_inputs"),
            manufacture_year=_parse_int_or_none(merged_obs.get("manufacture_year")),
            declaration_year=decl_yr,
            gel_per_usd=gel_override,
        )

        item = {
            "lot_id": lid,
            "vin": lot.get("vin"),
            "search": search_id,
            "auction": lot.get("auction"),
            "pr_state": lot.get("pr_state"),
            "pr_number": lot.get("pr_number"),
            "branch": lot.get("branch"),
            "card_path": lot.get("card_path"),
            "url": lot.get("url"),
            "year": lot.get("year"),
            "canonical_trim": lot.get("canonical_trim"),
            "canonical_engine": lot.get("canonical_engine"),
            "trim_engine_source": lot.get("trim_engine_source"),
            "mileage_k": lot.get("mileage_k"),
            "location": lot.get("location"),
            "desirability": d_res,
            "restoration_risk": r_res,
            "value_assessment": v_res,
            "manual_obs": merged_obs,
        }
        item["rendered"] = render_card_sections(item, scored_at)
        results.append(item)

        stored_lots[lid] = {
            "lot_id": lid,
            "vin": lot.get("vin"),
            "search": search_id,
            "scored_at": scored_at,
            "desirability": d_res,
            "restoration_risk": r_res,
            "value_assessment": v_res,
            "manual_obs": merged_obs,
        }

    scoring_state["updated_at"] = scored_at
    if args.write_state:
        save_json_state(state_path, scoring_state)

    chat_md = render_chat_summary(results, scored_at)
    report = {
        "schema_version": 1,
        "scored_at": scored_at,
        "state_written": bool(args.write_state),
        "lots_count": len(results),
        "skipped_no_profile": skipped_no_profile,
        "lots": results,
        "chat_summary_md": chat_md,
    }
    text = json.dumps(report, ensure_ascii=False, indent=2) + "\n"
    if args.out:
        Path(args.out).parent.mkdir(parents=True, exist_ok=True)
        Path(args.out).write_text(text, encoding="utf-8", newline="\n")
    if args.summary_only:
        print(chat_md, end="")
    elif not args.out:
        print(text, end="")
    return EXIT_OK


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
        "v_limit_usd": args.v_limit,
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


def _upsert_scoring_pr_comment(repo_root: Path, pr_number: int | None, scoring_block: str) -> dict[str, Any]:
    gh_bin = hist._find_gh()
    if not pr_number or not gh_bin:
        return {"skipped": True, "reason": "no_pr_number_or_gh_missing"}
    list_proc = subprocess.run(
        [gh_bin, "api", f"repos/{{owner}}/{{repo}}/issues/{pr_number}/comments", "--paginate"],
        cwd=str(repo_root),
        text=True,
        encoding="utf-8",
        errors="replace",
        capture_output=True,
    )
    existing_id = None
    existing_body = None
    if list_proc.returncode == 0 and list_proc.stdout.strip().startswith("["):
        for cm in json.loads(list_proc.stdout):
            body = cm.get("body") or ""
            if SCORING_COMMENT_START in body or hist.HISTORY_COMMENT_MARKER in body:
                existing_id = cm.get("id")
                existing_body = body
                break

    new_body = merge_pr_comment_body(existing_body, scoring_block)
    if existing_id:
        subprocess.run(
            [gh_bin, "api", "-X", "PATCH", f"repos/{{owner}}/{{repo}}/issues/comments/{existing_id}", "-f", f"body={new_body}"],
            cwd=str(repo_root),
            check=True,
            capture_output=True,
        )
        action = f"edited_comment:{existing_id}"
    else:
        subprocess.run(
            [gh_bin, "pr", "comment", str(pr_number), "--body", new_body],
            cwd=str(repo_root),
            check=True,
            capture_output=True,
        )
        action = "created_comment"

    subprocess.run(
        [gh_bin, "pr", "edit", str(pr_number), "--add-label", "scored"],
        cwd=str(repo_root),
        capture_output=True,
    )
    return {"skipped": False, "comment_action": action, "labels_added": ["scored"]}


def cmd_publish(args: argparse.Namespace) -> int:
    repo_root = Path(args.repo_root).resolve()
    report = json.loads(Path(args.report).read_text(encoding="utf-8"))
    lots = report.get("lots") or []
    dry_run = bool(args.dry_run)

    merged_updates: list[dict[str, Any]] = []
    open_updates: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []

    for item in lots:
        lid = item.get("lot_id")
        card_rel = item.get("card_path")
        if not lid or not card_rel:
            skipped.append({"lot_id": lid, "reason": "missing_lot_id_or_card_path"})
            continue
        if (repo_root / card_rel).exists():
            merged_updates.append({
                "lot_id": lid,
                "route": "main",
                "card_path": card_rel,
                "pr_number": item.get("pr_number"),
                "item": item,
            })
        elif item.get("branch"):
            open_updates.append({
                "lot_id": lid,
                "route": "lot_branch",
                "branch": item["branch"],
                "card_path": card_rel,
                "pr_number": item.get("pr_number"),
                "item": item,
            })
        else:
            skipped.append({"lot_id": lid, "reason": "no_card_in_main_and_no_open_branch"})

    if dry_run:
        preview = {
            "dry_run": True,
            "scored_at": report.get("scored_at"),
            "main_commit_files": [
                "state/lot_scoring.json",
                *[u["card_path"] for u in merged_updates],
            ],
            "merged_updates": [{k: val for k, val in u.items() if k != "item"} for u in merged_updates],
            "open_updates": [{k: val for k, val in u.items() if k != "item"} for u in open_updates],
            "skipped": skipped,
        }
        print(json.dumps(preview, ensure_ascii=False, indent=2))
        return EXIT_OK

    main_files: list[str] = []
    if (repo_root / "state" / "lot_scoring.json").exists():
        main_files.append("state/lot_scoring.json")
    for u in merged_updates:
        card_file = repo_root / u["card_path"]
        updated = apply_scoring_card_updates(card_file.read_text(encoding="utf-8"), u["item"]["rendered"])
        card_file.write_text(updated, encoding="utf-8", newline="\n")
        main_files.append(u["card_path"])

    if main_files:
        hist._run_git(repo_root, ["add", *main_files], check=True)
        if hist._run_git(repo_root, ["diff", "--cached", "--quiet"]).returncode != 0:
            msg = f"Scoring update {report.get('scored_at')}: {len(lots)} lots"
            hist._run_git(repo_root, ["commit", "-m", msg], check=True)
            if not args.no_push:
                hist._run_git(repo_root, ["push", "origin", "main"], check=True)

    pr_results: list[dict[str, Any]] = []
    for u in open_updates:
        branch = u["branch"]
        with tempfile.TemporaryDirectory(prefix="auctioneer_score_") as tmp:
            wt = Path(tmp) / "wt"
            add_wt = hist._run_git(repo_root, ["worktree", "add", "-B", branch, str(wt), f"origin/{branch}"])
            if add_wt.returncode != 0:
                hist._run_git(repo_root, ["worktree", "add", str(wt), branch], check=True)
            try:
                card_file = wt / u["card_path"]
                if not card_file.exists():
                    raise FileNotFoundError(f"Card missing on branch {branch}: {u['card_path']}")
                updated = apply_scoring_card_updates(card_file.read_text(encoding="utf-8"), u["item"]["rendered"])
                card_file.write_text(updated, encoding="utf-8", newline="\n")
                hist._run_git(wt, ["add", u["card_path"]], check=True)
                if hist._run_git(wt, ["diff", "--cached", "--quiet"]).returncode != 0:
                    hist._run_git(wt, ["commit", "-m", f"Scoring update {u['lot_id']} ({report.get('scored_at')})"], check=True)
                    if not args.no_push:
                        hist._run_git(wt, ["push", "origin", branch], check=True)
            finally:
                hist._run_git(repo_root, ["worktree", "remove", "--force", str(wt)])

        gh_res = _upsert_scoring_pr_comment(repo_root, u.get("pr_number"), u["item"]["rendered"]["pr_comment_block"])
        pr_results.append({"lot_id": u["lot_id"], "route": "lot_branch", "github": gh_res})

    for u in merged_updates:
        gh_res = _upsert_scoring_pr_comment(repo_root, u.get("pr_number"), u["item"]["rendered"]["pr_comment_block"])
        pr_results.append({"lot_id": u["lot_id"], "route": "main", "github": gh_res})

    print(json.dumps({"published": True, "results": pr_results, "skipped": skipped}, ensure_ascii=False, indent=2))
    return EXIT_OK


def cmd_audit(args: argparse.Namespace) -> int:
    repo_root = Path(args.repo_root).resolve()
    errors: list[str] = []
    warnings: list[str] = []

    try:
        cfg = load_scoring_config(repo_root)
    except Exception as exc:
        print(json.dumps({"ok": False, "errors": [str(exc)]}, ensure_ascii=False, indent=2))
        return EXIT_AUDIT_FAIL

    profiles = cfg.get("profiles") or {}
    searches_dir = repo_root / "searches"
    search_files = {p.stem: load_yaml_file(p) for p in sorted(searches_dir.glob("*.yaml"))}

    for sid, scfg in search_files.items():
        if sid not in profiles:
            errors.append(f"Active search `{sid}` is missing a profile in rules/scoring.yaml")
            continue
        prof = profiles[sid]
        weights = {k: float(v) for k, v in (prof.get("weights") or {}).items()}
        if any(v < 0 for v in weights.values()) or sum(weights.values()) <= 0:
            errors.append(f"Profile `{sid}` has invalid weights: {weights}")

        m_cfg = prof.get("mileage") or {}
        v_max = float(m_cfg.get("v_max", 0))
        p = float(m_cfg.get("p", 0))
        if v_max <= 0 or p <= 1.0:
            errors.append(f"Profile `{sid}` has invalid mileage params v_max={v_max}, p={p}")
        else:
            s0 = compute_s_mileage(0, v_max, p)
            sv = compute_s_mileage(v_max, v_max, p)
            if s0 is None or abs(s0 - 100.0) > 1e-9 or sv is None or abs(sv) > 1e-9:
                errors.append(f"Profile `{sid}` fails s_mileage boundary check: s(0)={s0}, s(v_max)={sv}")
            prev = 101.0
            for v_chk in range(0, int(v_max) + 1, 5):
                cur = compute_s_mileage(float(v_chk), v_max, p)
                if cur is None or cur >= prev:
                    errors.append(f"Profile `{sid}` fails monotonicity at v={v_chk}")
                prev = cur or 0.0

        # Check alignment with search included trims/years
        yr_range = (scfg.get("site") or {}).get("year") or []
        inc_trims = (scfg.get("trims") or {}).get("include") or []
        tby = prof.get("trim_by_year") or {}
        for tr in inc_trims:
            if tr not in tby:
                errors.append(f"Profile `{sid}` missing included trim `{tr}`")
            elif len(yr_range) == 2:
                for y in range(int(yr_range[0]), int(yr_range[1]) + 1):
                    if str(y) not in tby[tr] and y not in tby[tr]:
                        errors.append(f"Profile `{sid}` trim `{tr}` missing MY `{y}`")

        if weights.get("engine", 0.0) > 0:
            inc_eng = (scfg.get("engine") or {}).get("include") or []
            for eng in inc_eng:
                if eng not in (prof.get("engine_scores") or {}):
                    errors.append(f"Profile `{sid}` missing included engine `{eng}`")

    # Verify Restoration Risk weights
    rr_w = {k: float(v) for k, v in ((cfg.get("restoration_risk") or {}).get("weights") or {}).items()}
    if not rr_w or any(v < 0 for v in rr_w.values()) or abs(sum(rr_w.values()) - 1.0) > 1e-6:
        errors.append(f"restoration_risk.weights must sum to 1.0, got {rr_w}")

    # Verify Georgia customs 6-year cliff invariant
    va_cfg = cfg.get("value_assessment") or {}
    c6 = compute_georgia_customs(va_cfg, engine_cc=1984, manufacture_year=2021, declaration_year=2027)
    c7 = compute_georgia_customs(va_cfg, engine_cc=1984, manufacture_year=2020, declaration_year=2027)
    if c6["over_6y_cliff"] or not c7["over_6y_cliff"] or c7["excise_gel"] <= c6["excise_gel"] * 2.5:
        errors.append(f"Georgia customs cliff invariant failed: age6={c6}, age7={c7}")

    # Verify fee tables are monotonically ordered by max_bid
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

    # Check state/lot_scoring.json if present
    st_path = repo_root / "state" / "lot_scoring.json"
    if st_path.exists():
        try:
            st = json.loads(st_path.read_text(encoding="utf-8"))
            if st.get("schema_version") != 1 or not isinstance(st.get("lots"), dict):
                errors.append("state/lot_scoring.json has invalid top-level schema")
        except Exception as exc:
            errors.append(f"state/lot_scoring.json parse error: {exc}")

    ok = not errors
    print(json.dumps({
        "ok": ok,
        "profiles_checked": sorted(profiles.keys()),
        "errors": errors,
        "warnings": warnings,
    }, ensure_ascii=False, indent=2))
    return EXIT_OK if ok else EXIT_AUDIT_FAIL


# ---------------------------------------------------------------------------
# CLI Entrypoint
# ---------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Deterministic lot scoring CLI for AmberFoundry/auctioneer.")
    p.add_argument("--repo-root", default=str(REPO_ROOT_DEFAULT), help="Repository root path")
    sub = p.add_subparsers(dest="command", required=True)

    sp_plan = sub.add_parser("plan", help="Discover active lots and list missing scoring inputs")
    sp_plan.add_argument("--offline", action="store_true")
    sp_plan.add_argument("--include-sold", action="store_true")
    sp_plan.add_argument("--search", default=None)
    sp_plan.add_argument("--lots", default=None, help="Comma/space-separated lot_ids or VINs")
    sp_plan.add_argument("--only-merged", action="store_true")
    sp_plan.add_argument("--only-open", action="store_true")
    sp_plan.add_argument("--out", default=None)
    sp_plan.set_defaults(func=cmd_plan)

    sp_build = sub.add_parser("build", help="Compute D, R, V across active lots and render report")
    sp_build.add_argument("--obs", action="append", default=[], help="Path(s) to raw_scoring JSON observations")
    sp_build.add_argument("--offline", action="store_true")
    sp_build.add_argument("--include-sold", action="store_true")
    sp_build.add_argument("--search", default=None)
    sp_build.add_argument("--lots", default=None)
    sp_build.add_argument("--only-merged", action="store_true")
    sp_build.add_argument("--only-open", action="store_true")
    sp_build.add_argument("--declaration-year", type=int, default=None)
    sp_build.add_argument("--gel-rate", type=float, default=None)
    sp_build.add_argument("--write-state", action="store_true")
    sp_build.add_argument("--summary-only", action="store_true")
    sp_build.add_argument("--out", default=None)
    sp_build.set_defaults(func=cmd_build)

    sp_cv = sub.add_parser("calc-v", help="Standalone Georgia landed-cost and b_max calculator")
    sp_cv.add_argument("--profile", default="audi-q5-2021-2024")
    sp_cv.add_argument("--auction", default="Copart", choices=["Copart", "IAAI"])
    sp_cv.add_argument("--state", default="VA", help="US state code or location string, e.g. VA or 'Miami (FL)'")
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
    sp_cv.add_argument("--v-limit", type=float, default=None)
    sp_cv.set_defaults(func=cmd_calc_v)

    sp_pub = sub.add_parser("publish", help="Publish scoring results to state/lot_scoring.json, cards, and PR comments")
    sp_pub.add_argument("--report", required=True)
    sp_pub.add_argument("--dry-run", action="store_true")
    sp_pub.add_argument("--no-push", action="store_true")
    sp_pub.set_defaults(func=cmd_publish)

    sp_aud = sub.add_parser("audit", help="Validate rules/scoring.yaml and state/lot_scoring.json")
    sp_aud.add_argument("--offline", action="store_true")
    sp_aud.set_defaults(func=cmd_audit)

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
