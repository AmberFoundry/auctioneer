#!/usr/bin/env python3
"""Pure shared domain rules for AmberFoundry/auctioneer (zero I/O, zero internal imports).

Centralizes deterministic domain logic shared across `registry.py`, `monitor.py`,
`scoring.py`, and `migrate_v2_to_v3.py`:
  - VIN format validation and rule-based decoding (`decode_vin`)
  - Sale document jurisdiction stripping and classification (`classify_sale_doc`)
  - Damage keyword exclusions (`find_damage_exclusions`, `check_damage_exclusions`)
  - Search vehicle filter evaluation (`evaluate_vehicle_criteria`, `check_search_vehicle_filters`)
"""

from __future__ import annotations

import re
from typing import Any

LOT_ID_RE = re.compile(r"^[01]-\d+$")
VIN_RE = re.compile(r"^[A-HJ-NPR-Z0-9]{17}$")
STATE_SUFFIX_RE = re.compile(r"\s*\([A-Z]{2}\)\s*$")  # legacy 2-letter regex; kept for import compatibility
_TRAILING_PAREN_RE = re.compile(r"\s*\(([^()]+)\)\s*$")

# US states (50) + DC + US territories (PR, GU, AS, MP, VI) + Canadian provinces & territories (13)
_JURISDICTION_CODES: frozenset[str] = frozenset({
    "AL", "AK", "AZ", "AR", "CA", "CO", "CT", "DE", "FL", "GA",
    "HI", "ID", "IL", "IN", "IA", "KS", "KY", "LA", "ME", "MD",
    "MA", "MI", "MN", "MS", "MO", "MT", "NE", "NV", "NH", "NJ",
    "NM", "NY", "NC", "ND", "OH", "OK", "OR", "PA", "RI", "SC",
    "SD", "TN", "TX", "UT", "VT", "VA", "WA", "WV", "WI", "WY",
    "DC",
    "PR", "GU", "AS", "MP", "VI",
    "AB", "BC", "MB", "NB", "NL", "NS", "NT", "NU", "ON", "PE",
    "QC", "SK", "YT",
})

_JURISDICTION_NAMES: frozenset[str] = frozenset({
    "alabama", "alaska", "arizona", "arkansas", "california",
    "colorado", "connecticut", "delaware", "florida", "georgia",
    "hawaii", "idaho", "illinois", "indiana", "iowa",
    "kansas", "kentucky", "louisiana", "maine", "maryland",
    "massachusetts", "michigan", "minnesota", "mississippi", "missouri",
    "montana", "nebraska", "nevada", "new hampshire", "new jersey",
    "new mexico", "new york", "north carolina", "north dakota", "ohio",
    "oklahoma", "oregon", "pennsylvania", "rhode island", "south carolina",
    "south dakota", "tennessee", "texas", "utah", "vermont",
    "virginia", "washington", "west virginia", "wisconsin", "wyoming",
    "district of columbia", "washington dc", "washington d.c.",
    "puerto rico", "guam", "american samoa", "northern mariana islands",
    "u.s. virgin islands", "us virgin islands", "virgin islands",
    "alberta", "british columbia", "manitoba", "new brunswick",
    "newfoundland and labrador", "newfoundland", "northwest territories",
    "nova scotia", "nunavut", "ontario", "prince edward island",
    "quebec", "saskatchewan", "yukon",
})

# Standard ISO 3779 10th-char VIN model-year fallback (2010–2039 cycle; model_rules.year_codes takes priority)
ISO3779_VIN_YEAR_CODES: dict[str, int] = {
    "A": 2010, "B": 2011, "C": 2012, "D": 2013, "E": 2014,
    "F": 2015, "G": 2016, "H": 2017, "J": 2018, "K": 2019,
    "L": 2020, "M": 2021, "N": 2022, "P": 2023, "R": 2024,
    "S": 2025, "T": 2026, "V": 2027, "W": 2028, "X": 2029,
    "Y": 2030,
    "1": 2031, "2": 2032, "3": 2033, "4": 2034, "5": 2035,
    "6": 2036, "7": 2037, "8": 2038, "9": 2039,
}


def resolve_vin_rule_entry(
    model_rules: dict[str, Any] | None,
    code: str | None,
    year: int | None = None,
) -> dict[str, Any] | None:
    """Resolve a `vin_map` entry for `(code, year)`, merging optional `year_overrides`."""
    if not isinstance(model_rules, dict) or not code:
        return None
    vin_map = {str(k).upper(): v for k, v in (model_rules.get("vin_map") or {}).items()}
    base = vin_map.get(str(code).strip().upper())
    if not isinstance(base, dict):
        return None
    resolved = dict(base)
    overrides = base.get("year_overrides")
    if isinstance(overrides, dict) and year is not None:
        yr_int = int(year)
        ovr = overrides.get(yr_int)
        if ovr is None:
            ovr = overrides.get(str(yr_int))
        if isinstance(ovr, dict):
            resolved.update(ovr)
    resolved.pop("year_overrides", None)
    return resolved


def decode_vin(vin: str | None, model_rules: dict[str, Any], horsepower: int | None = None) -> dict[str, Any]:
    vin_clean = (vin or "").strip().upper()
    if not VIN_RE.fullmatch(vin_clean):
        return {
            "valid": False,
            "code": None,
            "trim": "unknown",
            "engine": None,
            "body": None,
            "drive": None,
            "transmission": None,
            "year_from_vin": None,
            "formatted_trim": "unknown",
            "confidence": "unknown",
            "decode_source": "invalid",
            "rule_matched": False,
            "has_possible_trims": False,
            "year_out_of_rule_years": False,
            "unknown_vin": True,
            "vin_power_mismatch": False,
            "rule_note_warning": None,
            "warnings": [f"Некорректный формат VIN: {vin!r}"],
        }

    warnings: list[str] = []
    wmi_allowed = [str(w).upper() for w in (model_rules.get("wmi") or [])]
    if wmi_allowed and vin_clean[:3] not in wmi_allowed:
        warnings.append(f"Неожиданный WMI `{vin_clean[:3]}` (ожидалось {wmi_allowed})")

    chassis = model_rules.get("chassis_check") or {}
    if chassis:
        start = int(chassis["start"]) - 1
        end = int(chassis["end"])
        expected = str(chassis["value"]).upper()
        actual = vin_clean[start:end]
        if actual != expected:
            warnings.append(f"Код кузова VIN[{start+1}..{end}]=`{actual}` (ожидалось `{expected}`)")

    year_codes = {str(k).upper(): int(v) for k, v in (model_rules.get("year_codes") or {}).items()}
    year_from_vin = year_codes.get(vin_clean[9])
    if year_from_vin is None:
        year_from_vin = ISO3779_VIN_YEAR_CODES.get(vin_clean[9])

    positions = [int(p) for p in model_rules.get("vin_positions", [])]
    code = "".join(vin_clean[p - 1] for p in positions)
    entry = resolve_vin_rule_entry(model_rules, code, year_from_vin)

    low_as_unknown = bool(model_rules.get("low_confidence_as_unknown", True))
    trim_fmt = str(model_rules.get("trim_format", "{trim}"))
    has_possible_trims = bool(entry and entry.get("possible_trims"))
    rule_years = [int(y) for y in (entry.get("years") or [])] if isinstance(entry, dict) else []
    year_out_of_rule_years = bool(entry and rule_years and year_from_vin is not None and year_from_vin not in rule_years)

    rule_note_warning: str | None = None
    if not entry:
        trim = "unknown"
        engine = None
        body = None
        drive = None
        transmission = None
        confidence = "unknown"
        unknown_vin = True
        formatted_trim = "unknown"
        warnings.append(f"Код VIN `{code}` (позиции {positions}) отсутствует в таблице правил.")
    else:
        raw_trim = str(entry.get("trim", "unknown"))
        engine = entry.get("engine")
        body = entry.get("body")
        drive = entry.get("drive")
        transmission = entry.get("transmission")
        confidence = str(entry.get("confidence", "unknown"))
        is_low = confidence in ("low", "unknown") or raw_trim == "unknown"
        unknown_vin = is_low and low_as_unknown
        if unknown_vin:
            trim = "unknown"
            formatted_trim = "unknown"
            if entry.get("note"):
                rule_note_warning = str(entry["note"])
                warnings.append(rule_note_warning)
            else:
                warnings.append(
                    f"Код VIN `{code}` имеет низкую/неизвестную уверенность (`{confidence}`); требуется ручная проверка."
                )
        else:
            trim = raw_trim
            formatted_trim = trim_fmt.format(trim=trim, engine=engine or "").strip()

    power_map = {int(k): str(v) for k, v in (model_rules.get("power_hp_to_engine") or {}).items()}
    hp_engine = power_map.get(int(horsepower)) if horsepower is not None else None
    vin_power_mismatch = False
    if hp_engine and engine and hp_engine != engine:
        vin_power_mismatch = True
        warnings.append(
            f"Конфликт VIN и мощности выдачи: VIN указывает `{engine}`, а мощность `{horsepower}HP` соответствует `{hp_engine}`."
        )
    elif hp_engine and not engine:
        engine = hp_engine

    return {
        "valid": True,
        "code": code,
        "trim": trim,
        "engine": engine,
        "body": body,
        "drive": drive,
        "transmission": transmission,
        "year_from_vin": year_from_vin,
        "formatted_trim": formatted_trim,
        "confidence": confidence,
        "decode_source": "rules",
        "rule_matched": bool(entry),
        "has_possible_trims": has_possible_trims,
        "year_out_of_rule_years": year_out_of_rule_years,
        "unknown_vin": unknown_vin,
        "vin_power_mismatch": vin_power_mismatch,
        "rule_note_warning": rule_note_warning,
        "warnings": warnings,
    }


def _strip_jurisdiction_suffix(raw: str) -> str:
    s = raw.strip()
    m = _TRAILING_PAREN_RE.search(s)
    if not m:
        return s
    inner = re.sub(r"\s+", " ", m.group(1)).strip()
    if inner.upper() in _JURISDICTION_CODES or inner.lower() in _JURISDICTION_NAMES:
        return s[:m.start()].strip()
    return s


def classify_sale_doc(sale_doc: str | None, common_rules: dict[str, Any]) -> str:
    raw = (sale_doc or "").strip()
    if not raw or raw in ("---", "N/A", "No information"):
        return "unverified"
    base = _strip_jurisdiction_suffix(raw)
    doc_rules = (common_rules or {}).get("sale_documents", {})

    for pat in doc_rules.get("parts_only_patterns", []):
        if re.search(pat, raw) or re.search(pat, base):
            return "parts_only"
    for pat in doc_rules.get("clean_patterns", []):
        if re.search(pat, base):
            return "clean"
    for pat in doc_rules.get("salvage_patterns", []):
        if re.search(pat, base):
            return "salvage"
    unverified_codes = {str(c).upper() for c in doc_rules.get("unverified_codes", [])}
    if base.upper() in unverified_codes:
        return "unverified"
    return "unverified"


def find_damage_exclusions(
    loss_type: str | None,
    primary_damage: str | None,
    secondary_damage: str | None,
    common_rules: dict[str, Any] | None,
    search_cfg: dict[str, Any] | None,
) -> list[str]:
    """Return all triggered damage exclusion reasons (at most one per source field)."""
    keywords = list(
        dict.fromkeys(
            [str(k) for k in ((common_rules or {}).get("exclude_damage") or [])]
            + [str(k) for k in ((search_cfg or {}).get("exclude_damage") or [])]
        )
    )
    fields = [
        ("loss", loss_type or ""),
        ("primary", primary_damage or ""),
        ("secondary", secondary_damage or ""),
    ]
    reasons: list[str] = []
    for source, text in fields:
        if not text:
            continue
        for kw in keywords:
            if re.search(rf"\b{re.escape(kw)}\b", str(text), re.I):
                reasons.append(f"damage_{source}:{kw.lower()}")
                break
    return reasons


def check_damage_exclusions(
    loss_type: str | None,
    primary_damage: str | None,
    secondary_damage: str | None,
    common_rules: dict[str, Any] | None,
    search_cfg: dict[str, Any] | None,
) -> tuple[bool, str | None]:
    reasons = find_damage_exclusions(loss_type, primary_damage, secondary_damage, common_rules, search_cfg)
    if reasons:
        return True, reasons[0]
    return False, None


def evaluate_vehicle_criteria(
    vehicle_fields: dict[str, Any],
    search_cfg: dict[str, Any],
    *,
    year: int | None = None,
    mileage_k: float | int | None = None,
) -> list[str]:
    """Evaluate all search vehicle criteria (year, odometer bounds, body, drive, engine, trims)."""
    reasons: list[str] = []
    site_cfg = search_cfg.get("site") or {}

    eff_year = year if year is not None else vehicle_fields.get("year")
    year_range = site_cfg.get("year")
    if year_range and eff_year is not None:
        if not (int(year_range[0]) <= int(eff_year) <= int(year_range[1])):
            reasons.append(f"year_out_of_range:{eff_year}")

    odo_range = site_cfg.get("odometer_mi")
    if odo_range and mileage_k is not None:
        min_mi = int(odo_range[0])
        if min_mi > 0 and float(mileage_k) < (min_mi / 1000.0):
            reasons.append(f"mileage_under_min:{mileage_k}k")
        max_k = int(odo_range[1]) / 1000.0
        if float(mileage_k) > max_k:
            reasons.append(f"mileage_over_max:{mileage_k}k")

    body_cfg = search_cfg.get("body") or {}
    body_exclude = {str(b).lower() for b in body_cfg.get("exclude", [])}
    body = vehicle_fields.get("body")
    if body and str(body).lower() != "unknown" and str(body).lower() in body_exclude:
        reasons.append(f"body_excluded:{body}")

    req_drive = site_cfg.get("drive")
    drive = vehicle_fields.get("drive")
    if req_drive and drive and str(drive).lower() not in ("unknown", str(req_drive).lower()):
        reasons.append(f"drive_excluded:{drive}")

    req_trans = site_cfg.get("transmission")
    trans_cfg = search_cfg.get("transmission") or {}
    trans_exclude = {str(t).lower() for t in trans_cfg.get("exclude", [])}
    trans_include = {str(t).lower() for t in trans_cfg.get("include", [])}
    transmission = vehicle_fields.get("transmission")
    if transmission and str(transmission).lower() != "unknown":
        t_low = str(transmission).lower()
        if req_trans and t_low != str(req_trans).lower():
            reasons.append(f"transmission_excluded:{transmission}")
        elif t_low in trans_exclude:
            reasons.append(f"transmission_excluded:{transmission}")
        elif trans_include and t_low not in trans_include:
            reasons.append(f"transmission_not_included:{transmission}")

    eng_cfg = search_cfg.get("engine") or {}
    eng_exclude = {str(e).lower() for e in eng_cfg.get("exclude", [])}
    eng_include = {str(e).lower() for e in eng_cfg.get("include", [])}
    eng = vehicle_fields.get("engine")
    if eng and str(eng).lower() != "unknown":
        if str(eng).lower() in eng_exclude:
            reasons.append(f"engine_excluded:{eng}")
        elif eng_include and str(eng).lower() not in eng_include:
            reasons.append(f"engine_not_included:{eng}")

    trims_cfg = search_cfg.get("trims") or {}
    trims_exclude = {str(t).lower() for t in trims_cfg.get("exclude", [])}
    trims_include = {str(t).lower() for t in trims_cfg.get("include", [])}
    trim = vehicle_fields.get("trim")
    if trim and str(trim).lower() != "unknown":
        if str(trim).lower() in trims_exclude:
            reasons.append(f"trim_excluded:{trim}")
        elif trims_include and str(trim).lower() not in trims_include:
            reasons.append(f"trim_not_included:{trim}")

    return reasons


def check_search_vehicle_filters(
    decoded: dict[str, Any],
    search_cfg: dict[str, Any],
    year: int | None,
    mileage_k: float | int | None,
) -> str | None:
    reasons = evaluate_vehicle_criteria(decoded, search_cfg, year=year, mileage_k=mileage_k)
    return reasons[0] if reasons else None
