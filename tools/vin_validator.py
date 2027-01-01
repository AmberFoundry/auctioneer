#!/usr/bin/env python3
"""Stdlib-only NHTSA vPIC fallback VIN validator & rules verifier for Auctioneer.

Design principles:
- Local `rules/<line>.yaml` is ALWAYS primary. NHTSA vPIC is invoked ONLY as a
  fallback for missing/low-confidence VIN codes, out-of-range `years`, or
  VIN-vs-horsepower mismatches (never for known-ambiguous codes with
  `possible_trims`, and never overriding `high`/`medium` local rules).
- Caches raw vPIC responses in `state/vpic_cache.json` keyed by VDS prefix +
  model year (`<VIN[:8]>:<ModelYear>`), making repeat runs offline & compact.
- Strict allowlist normalization from declarative `vpic:` config in
  `rules/<line>.yaml` protects against vPIC quirks (multi-trim comma lists,
  non-US Canadian trims like Progressiv/Technik, incomplete ErrorCode 14).
- Graceful degradation: network/API failures never crash monitoring.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT_DEFAULT = SCRIPT_DIR.parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import domain_rules  # noqa: E402
from mini_yaml import load_yaml_file  # noqa: E402

VPIC_BATCH_URL = "https://vpic.nhtsa.dot.gov/api/vehicles/DecodeVINValuesBatch/"
VPIC_MODES = ("auto", "cache-only", "off")
DEFAULT_CACHE_TTL_DAYS = 90
DEFAULT_TIMEOUT_SEC = 15.0
MAX_BATCH_SIZE = 45

VPIC_RAW_FIELDS = (
    "ErrorCode",
    "Make",
    "Model",
    "ModelYear",
    "Series",
    "Series2",
    "Trim",
    "Trim2",
    "BodyClass",
    "DriveType",
    "EngineHP",
    "FuelTypePrimary",
    "FuelTypeSecondary",
    "ElectrificationLevel",
)

# Error codes indicating invalid/incomplete NHTSA vPIC decode that must not be trusted.
FATAL_VPIC_ERROR_CODES = {"1", "3", "6", "7", "8", "11", "12", "14"}

_ISO3779_TRANSLIT = {
    **{str(i): i for i in range(10)},
    "A": 1, "B": 2, "C": 3, "D": 4, "E": 5, "F": 6, "G": 7, "H": 8,
    "J": 1, "K": 2, "L": 3, "M": 4, "N": 5, "P": 7, "R": 9,
    "S": 2, "T": 3, "U": 4, "V": 5, "W": 6, "X": 7, "Y": 8, "Z": 9,
}
_ISO3779_WEIGHTS = (8, 7, 6, 5, 4, 3, 2, 10, 0, 9, 8, 7, 6, 5, 4, 3, 2)

FetcherFn = Callable[[list[tuple[str, int | None]]], list[dict[str, str]]]


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def make_synthetic_vin(prefix8: str, year_char: str, plant: str = "1", serial: str = "000001") -> str:
    """Build a syntactically valid 17-char VIN with ISO 3779 check digit (for rules checks)."""
    p8 = prefix8.strip().upper()
    yc = year_char.strip().upper()
    pl = plant.strip().upper()
    raw = f"{p8}0{yc}{pl}{serial}"
    if len(raw) != 17:
        raise ValueError(f"Expected 17-char VIN template, got {raw!r}")
    total = sum(_ISO3779_TRANSLIT[ch] * w for ch, w in zip(raw, _ISO3779_WEIGHTS))
    rem = total % 11
    cd = "X" if rem == 10 else str(rem)
    return f"{p8}{cd}{yc}{pl}{serial}"


def vds_cache_key(vin: str, year: int | None) -> str:
    v = vin.strip().upper()
    suffix = str(int(year)) if year is not None else v[9]
    return f"{v[:8]}:{suffix}"


# ---------------------------------------------------------------------------
# VDS cache (`state/vpic_cache.json`)
# ---------------------------------------------------------------------------

def load_vpic_cache(cache_path: Path | None) -> dict[str, Any]:
    if cache_path is None or not cache_path.exists():
        return {"schema_version": 1, "updated_at": None, "entries": {}}
    try:
        data = json.loads(cache_path.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or not isinstance(data.get("entries"), dict):
            return {"schema_version": 1, "updated_at": None, "entries": {}}
        return data
    except Exception:
        return {"schema_version": 1, "updated_at": None, "entries": {}}


def save_vpic_cache(
    cache_path: Path,
    cache: dict[str, Any],
    *,
    prune_expired: bool = True,
    ttl_days: int = DEFAULT_CACHE_TTL_DAYS,
    now: datetime | None = None,
) -> None:
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    raw_entries = cache.get("entries") or {}
    if prune_expired:
        ref_now = now or datetime.now(timezone.utc)
        filtered = {
            k: v
            for k, v in raw_entries.items()
            if _is_entry_fresh(v, ttl_days=ttl_days, now=ref_now)
        }
    else:
        filtered = dict(raw_entries)
    ordered = {
        "schema_version": int(cache.get("schema_version", 1)),
        "updated_at": utc_now_iso(),
        "entries": dict(sorted(filtered.items())),
    }
    cache_path.write_text(
        json.dumps(ordered, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
        newline="\n",
    )


def _is_cacheable_vpic_raw(raw: dict[str, Any]) -> bool:
    """Return False for fatal/incomplete NHTSA vPIC responses that must not be cached for 90 days."""
    if not isinstance(raw, dict):
        return False
    err_str = str(raw.get("ErrorCode") or "").strip()
    err_codes = [c.strip() for c in err_str.split(",") if c.strip()]
    raw_model = str(raw.get("Model") or "").strip()
    if not err_codes or "0" not in err_codes or any(c in FATAL_VPIC_ERROR_CODES for c in err_codes) or not raw_model:
        return False
    return True


def _is_entry_fresh(
    entry: dict[str, Any],
    ttl_days: int = DEFAULT_CACHE_TTL_DAYS,
    now: datetime | None = None,
) -> bool:
    if not isinstance(entry, dict) or not isinstance(entry.get("raw"), dict):
        return False
    if not _is_cacheable_vpic_raw(entry["raw"]):
        return False
    fetched_at = entry.get("fetched_at")
    if not fetched_at:
        return True
    try:
        dt = datetime.fromisoformat(str(fetched_at).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        ref = now or datetime.now(timezone.utc)
        return (ref - dt) <= timedelta(days=ttl_days)
    except ValueError:
        return False


# ---------------------------------------------------------------------------
# HTTP batch transport (NHTSA vPIC API)
# ---------------------------------------------------------------------------

def _compact_raw_row(row: dict[str, Any]) -> dict[str, str]:
    return {fld: str(row.get(fld) or "").strip() for fld in VPIC_RAW_FIELDS}


def fetch_vpic_batch(
    items: list[tuple[str, int | None]],
    *,
    timeout: float = DEFAULT_TIMEOUT_SEC,
    url: str = VPIC_BATCH_URL,
) -> list[dict[str, str]]:
    """Query NHTSA vPIC batch endpoint for `(vin, model_year)` pairs."""
    if not items:
        return []
    all_rows: list[dict[str, str]] = []
    for i in range(0, len(items), MAX_BATCH_SIZE):
        chunk = items[i : i + MAX_BATCH_SIZE]
        data_parts = [
            f"{vin.strip().upper()},{int(yr)}" if yr is not None else vin.strip().upper()
            for vin, yr in chunk
        ]
        payload = urllib.parse.urlencode({"DATA": ";".join(data_parts), "format": "json"}).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=payload,
            method="POST",
            headers={
                "Content-Type": "application/x-www-form-urlencoded",
                "User-Agent": "auctioneer-vpic-validator/1.0",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                body = json.loads(resp.read().decode("utf-8"))
        except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
            raise RuntimeError(f"NHTSA vPIC request failed: {exc}") from exc

        results = body.get("Results")
        if not isinstance(results, list) or len(results) != len(chunk):
            raise RuntimeError(
                f"Unexpected NHTSA vPIC batch response length: got {len(results) if isinstance(results, list) else type(results)}, expected {len(chunk)}"
            )
        all_rows.extend(_compact_raw_row(r) for r in results)
    return all_rows


# ---------------------------------------------------------------------------
# Declarative normalization & strict validation
# ---------------------------------------------------------------------------

def _parse_int_hp(raw_hp: Any) -> int | None:
    if raw_hp in (None, ""):
        return None
    try:
        return int(round(float(str(raw_hp).strip())))
    except ValueError:
        m = re.search(r"(\d{2,3})", str(raw_hp))
        return int(m.group(1)) if m else None


def _strip_trim_prefixes(raw_trim: str, prefixes: list[str]) -> str:
    cleaned = re.sub(r"\s+", " ", raw_trim).strip()
    if not cleaned or not prefixes:
        return cleaned
    # Longest prefixes first so e.g. "S Line" matches before "S"
    ordered = sorted((str(p).strip() for p in prefixes if str(p).strip()), key=len, reverse=True)
    patterns = [
        re.compile(rf"^{re.escape(p).replace(r'\ ', r'\s+')}(?:\b|\s+)", re.I)
        for p in ordered
    ]
    while True:
        changed = False
        for pat in patterns:
            m = pat.match(cleaned)
            if m:
                cleaned = cleaned[m.end() :].strip()
                changed = True
                break
        if not changed:
            break
    return cleaned


def _strip_trim_suffixes(raw_trim: str, suffixes: list[str]) -> str:
    cleaned = re.sub(r"\s+", " ", raw_trim).strip()
    if not cleaned or not suffixes:
        return cleaned
    ordered = sorted((str(s).strip() for s in suffixes if str(s).strip()), key=len, reverse=True)
    patterns = [
        re.compile(rf"(?:\b|\s+){re.escape(s).replace(r'\ ', r'\s+')}$", re.I)
        for s in ordered
    ]
    while True:
        changed = False
        for pat in patterns:
            m = pat.search(cleaned)
            if m:
                candidate = cleaned[: m.start()].strip()
                if candidate:
                    cleaned = candidate
                    changed = True
                    break
        if not changed:
            break
    return cleaned


def _known_trims_map(model_rules: dict[str, Any]) -> dict[str, str]:
    vpic_cfg = model_rules.get("vpic") or {}
    known = vpic_cfg.get("known_trims")
    if isinstance(known, list) and known:
        return {str(t).strip().lower(): str(t).strip() for t in known if str(t).strip()}
    # Fallback: derive from vin_map if vpic.known_trims omitted
    out: dict[str, str] = {}
    for entry in (model_rules.get("vin_map") or {}).values():
        if not isinstance(entry, dict):
            continue
        tr = str(entry.get("trim") or "").strip()
        if tr and tr.lower() != "unknown":
            out[tr.lower()] = tr
        for pt in entry.get("possible_trims") or []:
            ps = str(pt).strip()
            if ps:
                out[ps.lower()] = ps
        for ovr in (entry.get("year_overrides") or {}).values():
            if not isinstance(ovr, dict):
                continue
            tr_o = str(ovr.get("trim") or "").strip()
            if tr_o and tr_o.lower() != "unknown":
                out[tr_o.lower()] = tr_o
            for pt in ovr.get("possible_trims") or []:
                ps = str(pt).strip()
                if ps:
                    out[ps.lower()] = ps
    return out


def _merged_trim_aliases(model_rules: dict[str, Any]) -> dict[str, str]:
    out: dict[str, str] = {}
    for src in (model_rules.get("trim_aliases") or {}, (model_rules.get("vpic") or {}).get("trim_aliases") or {}):
        if isinstance(src, dict):
            for k, v in src.items():
                out[str(k).strip().lower()] = str(v).strip()
    return out


def _engine_trim_aliases(model_rules: dict[str, Any], engine: str | None) -> dict[str, str]:
    if not engine:
        return {}
    by_eng = (model_rules.get("vpic") or {}).get("trim_aliases_by_engine") or {}
    if not isinstance(by_eng, dict):
        return {}
    eng_l = str(engine).strip().lower()
    for eng_k, mapping in by_eng.items():
        if str(eng_k).strip().lower() == eng_l and isinstance(mapping, dict):
            return {str(k).strip().lower(): str(v).strip() for k, v in mapping.items()}
    return {}


def normalize_vpic_raw(
    raw: dict[str, Any],
    model_rules: dict[str, Any],
    *,
    expected_year: int | None = None,
    horsepower: int | None = None,
) -> dict[str, Any]:
    """Validate and normalize a single raw NHTSA vPIC response against `model_rules`."""
    warnings: list[str] = []
    err_str = str(raw.get("ErrorCode") or "").strip()
    err_codes = [c.strip() for c in err_str.split(",") if c.strip()]
    raw_make = str(raw.get("Make") or "").strip()
    raw_model = str(raw.get("Model") or "").strip()
    raw_year_str = str(raw.get("ModelYear") or "").strip()
    raw_series = str(raw.get("Series") or "").strip()
    raw_series2 = str(raw.get("Series2") or "").strip()
    raw_trim = str(raw.get("Trim") or "").strip()
    raw_trim2 = str(raw.get("Trim2") or "").strip()
    raw_body_class = str(raw.get("BodyClass") or "").strip()
    raw_drive = str(raw.get("DriveType") or "").strip()
    raw_hp = _parse_int_hp(raw.get("EngineHP"))
    raw_elec = str(raw.get("ElectrificationLevel") or "").strip()

    if not err_codes or "0" not in err_codes or any(c in FATAL_VPIC_ERROR_CODES for c in err_codes) or not raw_model:
        return {
            "status": "error",
            "trim": None,
            "engine": None,
            "body": None,
            "drive": None,
            "raw_trim": raw_trim,
            "raw_trim2": raw_trim2,
            "raw_series": raw_series,
            "raw_hp": raw_hp,
            "warnings": [f"NHTSA vPIC вернул неполный/ошибочный ответ (ErrorCode=`{err_str}`, Model=`{raw_model}`)."],
        }

    vpic_cfg = model_rules.get("vpic") or {}
    expected_make = str(vpic_cfg.get("expected_make") or model_rules.get("make") or "").strip()
    expected_models = [
        str(m).strip()
        for m in (vpic_cfg.get("expected_models") or [model_rules.get("model") or ""])
        if str(m).strip()
    ]

    if expected_make and raw_make.lower() != expected_make.lower():
        return {
            "status": "mismatch",
            "trim": None,
            "engine": None,
            "body": None,
            "drive": None,
            "raw_trim": raw_trim,
            "raw_trim2": raw_trim2,
            "raw_series": raw_series,
            "raw_hp": raw_hp,
            "warnings": [f"NHTSA vPIC Make=`{raw_make}` не совпадает с правилами (`{expected_make}`)."],
        }

    if expected_models and raw_model.lower() not in {m.lower() for m in expected_models}:
        return {
            "status": "mismatch",
            "trim": None,
            "engine": None,
            "body": None,
            "drive": None,
            "raw_trim": raw_trim,
            "raw_trim2": raw_trim2,
            "raw_series": raw_series,
            "raw_hp": raw_hp,
            "warnings": [f"NHTSA vPIC Model=`{raw_model}` не совпадает с правилами ({expected_models})."],
        }

    if expected_year is not None and raw_year_str.isdigit() and int(raw_year_str) != int(expected_year):
        return {
            "status": "mismatch",
            "trim": None,
            "engine": None,
            "body": None,
            "drive": None,
            "raw_trim": raw_trim,
            "raw_trim2": raw_trim2,
            "raw_series": raw_series,
            "raw_hp": raw_hp,
            "warnings": [f"NHTSA vPIC ModelYear=`{raw_year_str}` не совпадает с ожидаемым `{expected_year}`."],
        }

    # Body: Series takes priority (catches Audi Q5 Sportback even when BodyClass is SUV/MPV)
    body: str | None = None
    series_map = {str(k).strip().lower(): str(v).strip() for k, v in (vpic_cfg.get("series_to_body") or {}).items()}
    for ser in (raw_series, raw_series2):
        if ser and ser.lower() in series_map:
            body = series_map[ser.lower()]
            break
    if body is None and raw_body_class:
        b_low = raw_body_class.lower()
        if "sport utility" in b_low or "suv" in b_low or "mpv" in b_low:
            body = "SUV"
        elif "hatchback" in b_low or "liftback" in b_low:
            body = "Hatchback"
        elif "sedan" in b_low or "saloon" in b_low:
            body = "Sedan"

    # Drive
    drive: str | None = None
    d_low = raw_drive.lower()
    if any(tok in d_low for tok in ("awd", "all-wheel", "4wd", "4-wheel")):
        drive = "AWD"
    elif any(tok in d_low for tok in ("fwd", "front-wheel", "4x2")):
        drive = "FWD"
    elif raw_trim and re.search(r"\b(?:4motion|quattro)\b", raw_trim, re.I):
        drive = "AWD"

    # Engine: electrification override + HP lookup
    power_map = {int(k): str(v) for k, v in (model_rules.get("power_hp_to_engine") or {}).items()}
    elec_overrides = {
        str(k).strip().lower(): str(v).strip()
        for k, v in (vpic_cfg.get("electrification_engine_overrides") or {}).items()
    }
    engine_from_elec: str | None = None
    if raw_elec and elec_overrides:
        e_low = raw_elec.lower()
        for needle, eng_name in elec_overrides.items():
            if needle in e_low:
                engine_from_elec = eng_name
                break
    engine_from_hp = power_map.get(raw_hp) if raw_hp is not None else None
    engine = engine_from_elec or engine_from_hp
    if engine_from_elec and engine_from_hp and engine_from_elec != engine_from_hp:
        warnings.append(
            f"vPIC конфликт мотора: Electrification=`{raw_elec}` ({engine_from_elec}) vs EngineHP=`{raw_hp}` ({engine_from_hp})."
        )
    if horsepower is not None:
        listing_eng = power_map.get(int(horsepower))
        if listing_eng and engine and listing_eng != engine:
            warnings.append(
                f"Конфликт vPIC и мощности выдачи: vPIC указывает `{engine}`, а мощность `{horsepower}HP` соответствует `{listing_eng}`."
            )

    # Trim: ambiguity check -> prefix strip -> alias -> strict known_trims allowlist
    if not raw_trim:
        warnings.append("NHTSA vPIC не вернул поле Trim.")
        return {
            "status": "unmapped",
            "trim": None,
            "engine": engine,
            "body": body,
            "drive": drive,
            "raw_trim": raw_trim,
            "raw_trim2": raw_trim2,
            "raw_series": raw_series,
            "raw_hp": raw_hp,
            "warnings": warnings,
        }

    if "," in raw_trim or "/" in raw_trim:
        warnings.append(f"NHTSA vPIC вернул составную/неоднозначную комплектацию `{raw_trim}` — оставлено `unknown`.")
        return {
            "status": "ambiguous",
            "trim": None,
            "engine": engine,
            "body": body,
            "drive": drive,
            "raw_trim": raw_trim,
            "raw_trim2": raw_trim2,
            "raw_series": raw_series,
            "raw_hp": raw_hp,
            "warnings": warnings,
        }

    prefixes = list(vpic_cfg.get("strip_prefixes") or [])
    suffixes = list(vpic_cfg.get("strip_suffixes") or [])
    cleaned = _strip_trim_suffixes(_strip_trim_prefixes(raw_trim, prefixes), suffixes)
    aliases = _merged_trim_aliases(model_rules)
    eng_aliases = _engine_trim_aliases(model_rules, engine)
    cleaned_l = cleaned.lower()
    aliased = eng_aliases.get(cleaned_l, aliases.get(cleaned_l, cleaned))
    known_map = _known_trims_map(model_rules)
    canonical = known_map.get(aliased.lower())

    if canonical is None:
        warnings.append(
            f"NHTSA vPIC вернул комплектацию `{cleaned}` (raw: `{raw_trim}`), отсутствующую в known_trims (возможно non-US/ошибка vPIC) — оставлено `unknown`."
        )
        return {
            "status": "unmapped",
            "trim": None,
            "engine": engine,
            "body": body,
            "drive": drive,
            "raw_trim": raw_trim,
            "raw_trim2": raw_trim2,
            "raw_series": raw_series,
            "raw_hp": raw_hp,
            "warnings": warnings,
        }

    return {
        "status": "resolved",
        "trim": canonical,
        "engine": engine,
        "body": body,
        "drive": drive,
        "raw_trim": raw_trim,
        "raw_trim2": raw_trim2,
        "raw_series": raw_series,
        "raw_hp": raw_hp,
        "warnings": warnings,
    }


# ---------------------------------------------------------------------------
# Fallback trigger & batch resolver for `tools/monitor.py`
# ---------------------------------------------------------------------------

def needs_vpic_fallback(decoded: dict[str, Any]) -> tuple[bool, str | None]:
    """Decide whether a locally decoded VIN should be verified via NHTSA vPIC."""
    if not decoded.get("valid"):
        return False, None
    # Confirmed SSOT vehicle passports must not be downgraded or re-queried via vPIC
    if decoded.get("decode_source") == "vehicle_passport":
        return False, None
    # Intentionally ambiguous VINs (e.g. Tiguan MY2021 pos4=2/3) must NOT call vPIC
    if decoded.get("has_possible_trims"):
        return False, None
    if decoded.get("unknown_vin"):
        reason = "missing_in_vin_map" if not decoded.get("rule_matched") else "low_confidence_rule"
        return True, reason
    if decoded.get("year_out_of_rule_years"):
        return True, "year_out_of_rule_years"
    if decoded.get("vin_power_mismatch"):
        return True, "vin_power_mismatch"
    return False, None


def resolve_batch_for_lots(
    candidates: list[dict[str, Any]],
    model_rules: dict[str, Any],
    *,
    mode: str = "auto",
    cache_path: Path | None = None,
    overlay_entries: dict[str, Any] | None = None,
    refresh: bool = False,
    ttl_days: int = DEFAULT_CACHE_TTL_DAYS,
    save_cache: bool = True,
    fetcher: FetcherFn | None = None,
) -> dict[str, Any]:
    """Resolve fallback candidates via VDS cache + batched NHTSA vPIC API.

    Each item in `candidates` is:
      {"lot_id": str, "vin": str, "year": int | None, "horsepower": int | None,
       "decoded": dict, "trigger_reason": str}

    Returns:
      {
        "resolved_by_lot": {lot_id: updated_decoded_dict},
        "vpic_resolutions": [...],
        "vpic_rule_suggestions": [...],
        "vpic_warnings": [...],
        "cache_hits": int,
        "fetched_count": int,
      }
    """
    if mode not in VPIC_MODES:
        raise ValueError(f"Unsupported vPIC mode {mode!r}; expected one of {VPIC_MODES}")

    if mode == "off" or not candidates:
        return {
            "resolved_by_lot": {},
            "vpic_resolutions": [],
            "vpic_rule_suggestions": [],
            "vpic_warnings": [],
            "cache_hits": 0,
            "fetched_count": 0,
            "pending_cache": None,
        }

    cache = load_vpic_cache(cache_path)
    entries: dict[str, Any] = cache.setdefault("entries", {})
    now_dt = datetime.now(timezone.utc)
    now_iso = now_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    cache_dirty = False
    if isinstance(overlay_entries, dict):
        for ok, ov in overlay_entries.items():
            if ok not in entries and _is_entry_fresh(ov, ttl_days=ttl_days, now=now_dt):
                entries[ok] = ov
                cache_dirty = True

    # Group unique VDS keys to avoid duplicate requests
    key_to_sample: dict[str, tuple[str, int | None]] = {}
    for cand in candidates:
        key = vds_cache_key(cand["vin"], cand.get("year"))
        key_to_sample.setdefault(key, (cand["vin"], cand.get("year")))

    raw_by_key: dict[str, dict[str, str]] = {}
    missing_keys: list[str] = []
    cache_hits = 0

    for key in sorted(key_to_sample.keys()):
        cached_entry = entries.get(key)
        if not refresh and cached_entry is not None and _is_entry_fresh(cached_entry, ttl_days=ttl_days, now=now_dt):
            raw_by_key[key] = cached_entry["raw"]
            cache_hits += 1
        else:
            missing_keys.append(key)

    vpic_warnings: list[str] = []
    fetched_count = 0
    if missing_keys and mode == "auto":
        fetch_fn = fetcher or fetch_vpic_batch
        query_pairs = [key_to_sample[k] for k in missing_keys]
        try:
            fetched_rows = fetch_fn(query_pairs)
            for key, raw_row in zip(missing_keys, fetched_rows):
                compact = _compact_raw_row(raw_row)
                raw_by_key[key] = compact
                fetched_count += 1
                if _is_cacheable_vpic_raw(compact):
                    entries[key] = {"fetched_at": now_iso, "raw": compact}
                    cache_dirty = True
            if save_cache and cache_path is not None and cache_dirty:
                save_vpic_cache(cache_path, cache)
                cache_dirty = False
        except Exception as exc:
            vpic_warnings.append(f"vpic_unavailable: {exc}")

    if save_cache and cache_path is not None and cache_dirty:
        save_vpic_cache(cache_path, cache, ttl_days=ttl_days, now=now_dt)
        cache_dirty = False

    trim_fmt = str(model_rules.get("trim_format", "{trim}"))
    resolved_by_lot: dict[str, dict[str, Any]] = {}
    vpic_resolutions: list[dict[str, Any]] = []
    suggestions_map: dict[tuple[str, str, str | None, str | None, str | None], dict[str, Any]] = {}

    for cand in candidates:
        lid = str(cand["lot_id"])
        vin = str(cand["vin"]).strip().upper()
        year = cand.get("year")
        hp = cand.get("horsepower")
        trigger = str(cand.get("trigger_reason") or "unknown")
        orig = dict(cand["decoded"])
        orig["warnings"] = list(orig.get("warnings") or [])
        key = vds_cache_key(vin, year)
        keep_strong_rule = (
            trigger == "vin_power_mismatch"
            and orig.get("confidence") in ("high", "medium")
            and not orig.get("unknown_vin")
        )

        raw_row = raw_by_key.get(key)
        if raw_row is None:
            status = "cache_miss" if mode == "cache-only" else "unavailable"
            if status == "unavailable":
                orig["warnings"].append("vpic_unavailable: не удалось запросить NHTSA vPIC; оставлена локальная расшифровка.")
            vpic_resolutions.append({
                "lot_id": lid,
                "vin": vin,
                "vds_key": key,
                "trigger": trigger,
                "status": status,
                "resolved_fields": None,
            })
            resolved_by_lot[lid] = orig
            continue

        norm = normalize_vpic_raw(raw_row, model_rules, expected_year=year, horsepower=hp)
        res_entry: dict[str, Any] = {
            "lot_id": lid,
            "vin": vin,
            "vds_key": key,
            "trigger": trigger,
            "status": norm["status"],
            "raw_trim": norm.get("raw_trim"),
            "raw_series": norm.get("raw_series"),
            "resolved_fields": None,
        }

        if norm["status"] == "resolved" and norm.get("trim"):
            eff_trim = norm["trim"]
            eff_engine = norm.get("engine") or orig.get("engine")
            eff_body = norm.get("body") or orig.get("body")
            eff_drive = norm.get("drive") or orig.get("drive")

            if keep_strong_rule:
                updated = dict(orig)
                merged_warnings = list(orig["warnings"])
                for w in norm["warnings"]:
                    if w not in merged_warnings:
                        merged_warnings.append(w)

                if norm["trim"] == orig.get("trim") and norm.get("engine") == orig.get("engine"):
                    # vPIC confirmed the strong local rule; preserve rules provenance & clear mismatch flag
                    # while keeping the listing HP conflict warning in warnings.
                    updated.update({
                        "body": orig.get("body") or norm.get("body"),
                        "drive": orig.get("drive") or norm.get("drive"),
                        "decode_source": orig.get("decode_source") or "rules",
                        "confidence": orig.get("confidence"),
                        "vin_power_mismatch": False,
                        "warnings": merged_warnings,
                    })
                else:
                    # vPIC disagreed with a strong local rule: keep strong local rule & flag explicit divergence.
                    div_warn = (
                        f"Расхождение rules vs vPIC: локальное правило (`{orig.get('confidence')}`) указывает "
                        f"`{orig.get('trim')}` / `{orig.get('engine')}`, тогда как NHTSA vPIC указывает "
                        f"`{norm.get('trim')}` / `{norm.get('engine')}` — сохранено локальное правило."
                    )
                    if div_warn not in merged_warnings:
                        merged_warnings.append(div_warn)
                    updated.update({
                        "decode_source": orig.get("decode_source") or "rules",
                        "confidence": orig.get("confidence"),
                        "warnings": merged_warnings,
                    })

                resolved_by_lot[lid] = updated
                res_entry["resolved_fields"] = {
                    "trim": eff_trim,
                    "engine": eff_engine,
                    "body": eff_body,
                    "drive": eff_drive,
                }
            else:
                # Re-evaluate power mismatch with validated engine
                power_map = {int(k): str(v) for k, v in (model_rules.get("power_hp_to_engine") or {}).items()}
                hp_eng = power_map.get(int(hp)) if hp is not None else None
                new_power_mismatch = bool(hp_eng and eff_engine and hp_eng != eff_engine)

                # Remove stale missing/low-confidence warnings when vPIC cleanly resolved the code
                kept_warnings = [
                    w
                    for w in orig["warnings"]
                    if "отсутствует в таблице правил" not in w
                    and "низкую/неизвестную уверенность" not in w
                    and (new_power_mismatch or "Конфликт VIN и мощности выдачи" not in w)
                ]
                kept_warnings.extend(norm["warnings"])

                updated = dict(orig)
                updated.update({
                    "trim": eff_trim,
                    "engine": eff_engine,
                    "body": eff_body,
                    "drive": eff_drive,
                    "formatted_trim": trim_fmt.format(trim=eff_trim, engine=eff_engine or "").strip(),
                    "confidence": "vpic",
                    "decode_source": "vpic_fallback",
                    "unknown_vin": False,
                    "vin_power_mismatch": new_power_mismatch,
                    "warnings": kept_warnings,
                })
                resolved_by_lot[lid] = updated
                res_entry["resolved_fields"] = {
                    "trim": eff_trim,
                    "engine": eff_engine,
                    "body": eff_body,
                    "drive": eff_drive,
                }

                # Build rule suggestion for owner when local rule was missing, low-conf, or missing this year
                if trigger in ("missing_in_vin_map", "low_confidence_rule", "year_out_of_rule_years"):
                    code = str(orig.get("code") or "")
                    skey = (code, eff_trim, eff_engine, eff_body, eff_drive)
                    sug = suggestions_map.get(skey)
                    if sug is None:
                        sug = {
                            "code": code,
                            "trim": eff_trim,
                            "engine": eff_engine,
                            "body": eff_body,
                            "drive": eff_drive,
                            "years": [],
                            "vds_keys": [],
                            "sample_vins": [],
                            "reason": trigger,
                        }
                        suggestions_map[skey] = sug
                    if year is not None and int(year) not in sug["years"]:
                        sug["years"].append(int(year))
                        sug["years"].sort()
                    if key not in sug["vds_keys"]:
                        sug["vds_keys"].append(key)
                    if vin not in sug["sample_vins"] and len(sug["sample_vins"]) < 3:
                        sug["sample_vins"].append(vin)

        else:
            # Did NOT resolve cleanly (ambiguous / unmapped / mismatch / error)
            updated = dict(orig)
            updated["warnings"] = list(orig["warnings"]) + list(norm["warnings"])
            if keep_strong_rule:
                # Preserve strong local rule provenance (`rules` + `high`/`medium`); do not degrade to `vpic_*`!
                updated["decode_source"] = orig.get("decode_source") or "rules"
                updated["confidence"] = orig.get("confidence")
            else:
                # Apply reliable body/drive/engine on clean Make/Model match even if trim is ambiguous/unmapped
                if norm["status"] in ("ambiguous", "unmapped"):
                    if norm.get("body") and (not updated.get("body") or updated.get("body") == "SUV"):
                        updated["body"] = norm["body"]
                    if norm.get("drive") and not updated.get("drive"):
                        updated["drive"] = norm["drive"]
                    if norm.get("engine") and not updated.get("engine"):
                        updated["engine"] = norm["engine"]
                    # If a year was outside local rule's `years` and vPIC returned unmapped/ambiguous
                    # (e.g. MY2021 Audi Q5 `EA` = Canadian Progressiv), downgrade to unknown instead of mislabeling!
                    if trigger == "year_out_of_rule_years":
                        updated["trim"] = "unknown"
                        updated["formatted_trim"] = "unknown"
                        updated["unknown_vin"] = True
                        updated["confidence"] = "unknown"
                updated["decode_source"] = f"vpic_{norm['status']}"
            resolved_by_lot[lid] = updated

        vpic_resolutions.append(res_entry)

    return {
        "resolved_by_lot": resolved_by_lot,
        "vpic_resolutions": vpic_resolutions,
        "vpic_rule_suggestions": sorted(suggestions_map.values(), key=lambda x: (x["code"], x["trim"])),
        "vpic_warnings": vpic_warnings,
        "cache_hits": cache_hits,
        "fetched_count": fetched_count,
        "pending_cache": cache if cache_dirty else None,
    }


# ---------------------------------------------------------------------------
# Standalone CLI (`decode`, `check-rules`)
# ---------------------------------------------------------------------------

def _synthetic_vin_for_rule(code: str, year: int, model_rules: dict[str, Any]) -> str | None:
    wmis = model_rules.get("wmi") or []
    year_codes = {int(v): str(k).upper() for k, v in (model_rules.get("year_codes") or {}).items()}
    positions = [int(p) for p in (model_rules.get("vin_positions") or [])]
    chassis = model_rules.get("chassis_check") or {}
    if not wmis or year not in year_codes or not positions or not chassis:
        return None
    chars = ["A"] * 8
    wmi = str(wmis[0]).upper()
    chars[0:3] = list(wmi)
    # Put chassis check value into positions start..end (1-based)
    c_start = int(chassis["start"]) - 1
    c_end = int(chassis["end"])
    c_val = str(chassis["value"]).upper()
    chars[c_start:c_end] = list(c_val)
    # Model-specific filler at pos6 for Audi Q3 (`C`) vs Audi Q5 (`A`)
    if wmi == "WA1" and c_val == "F3":
        chars[5] = "C"
    for pos, ch in zip(positions, code.upper()):
        chars[pos - 1] = ch
    plant = "M" if wmi == "3VV" else ("2" if c_val == "FY" else "1")
    return make_synthetic_vin("".join(chars), year_codes[year], plant=plant)


def _cmd_decode(args: argparse.Namespace) -> int:
    repo_root = Path(args.repo_root).resolve()
    vin = args.vin.strip().upper()
    model_rules: dict[str, Any] = {}
    if args.search:
        scfg = load_yaml_file(repo_root / "searches" / f"{args.search}.yaml")
        mpath = repo_root / str(scfg["model_rules"])
        model_rules = load_yaml_file(mpath)
    year = args.year
    if year is None and model_rules:
        yc = {str(k).upper(): int(v) for k, v in (model_rules.get("year_codes") or {}).items()}
        year = yc.get(vin[9]) if len(vin) == 17 else None

    cache_path = repo_root / "state" / "vpic_cache.json"
    cache = load_vpic_cache(cache_path)
    key = vds_cache_key(vin, year)
    raw = None
    from_cache = False
    if not args.refresh and key in cache.get("entries", {}) and _is_entry_fresh(cache["entries"][key]):
        raw = cache["entries"][key]["raw"]
        from_cache = True
    elif args.vpic_mode == "auto":
        rows = fetch_vpic_batch([(vin, year)])
        raw = rows[0]
        if not args.no_cache_write and _is_cacheable_vpic_raw(raw):
            cache.setdefault("entries", {})[key] = {"fetched_at": utc_now_iso(), "raw": raw}
            save_vpic_cache(cache_path, cache)

    out: dict[str, Any] = {
        "vin": vin,
        "year": year,
        "vds_key": key,
        "from_cache": from_cache,
        "raw": raw,
    }
    if raw is not None and model_rules:
        out["normalized"] = normalize_vpic_raw(raw, model_rules, expected_year=year)
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


def _cmd_check_rules(args: argparse.Namespace) -> int:
    repo_root = Path(args.repo_root).resolve()
    search_files = sorted((repo_root / "searches").glob("*.yaml"))
    if args.search:
        search_files = [repo_root / "searches" / f"{args.search}.yaml"]

    cache_path = repo_root / "state" / "vpic_cache.json"
    cache = load_vpic_cache(cache_path)
    entries = cache.setdefault("entries", {})
    now_dt = datetime.now(timezone.utc)
    now_iso = now_dt.strftime("%Y-%m-%dT%H:%M:%SZ")

    checks: list[dict[str, Any]] = []
    for sf in search_files:
        scfg = load_yaml_file(sf)
        mrules = load_yaml_file(repo_root / str(scfg["model_rules"]))
        all_years = sorted(int(v) for v in (mrules.get("year_codes") or {}).values())
        for code, entry in (mrules.get("vin_map") or {}).items():
            if not isinstance(entry, dict):
                continue
            yrs = [int(y) for y in (entry.get("years") or all_years)]
            for yr in yrs:
                vin = _synthetic_vin_for_rule(str(code), yr, mrules)
                if vin:
                    resolved_entry = domain_rules.resolve_vin_rule_entry(mrules, str(code), yr) or entry
                    checks.append({
                        "search": scfg.get("id") or sf.stem,
                        "code": str(code),
                        "year": yr,
                        "vin": vin,
                        "vds_key": vds_cache_key(vin, yr),
                        "entry": resolved_entry,
                        "model_rules": mrules,
                    })

    # Fetch missing VDS keys in batch
    raw_by_key: dict[str, dict[str, Any]] = {}
    missing: dict[str, tuple[str, int]] = {}
    for chk in checks:
        k = chk["vds_key"]
        if not args.refresh and k in entries and _is_entry_fresh(entries[k], now=now_dt):
            raw_by_key[k] = entries[k]["raw"]
        else:
            missing.setdefault(k, (chk["vin"], chk["year"]))

    fetched = 0
    cache_dirty = False
    if missing and args.vpic_mode == "auto":
        ordered_keys = sorted(missing.keys())
        rows = fetch_vpic_batch([missing[k] for k in ordered_keys])
        for k, row in zip(ordered_keys, rows):
            raw_by_key[k] = row
            fetched += 1
            if _is_cacheable_vpic_raw(row):
                entries[k] = {"fetched_at": now_iso, "raw": row}
                cache_dirty = True
        if not args.no_cache_write and cache_dirty:
            save_vpic_cache(cache_path, cache)

    report_rows: list[dict[str, Any]] = []
    discrepancies = 0
    for chk in checks:
        raw = raw_by_key.get(chk["vds_key"])
        if raw is None:
            report_rows.append({"search": chk["search"], "code": chk["code"], "year": chk["year"], "status": "no_cache"})
            continue
        norm = normalize_vpic_raw(raw, chk["model_rules"], expected_year=chk["year"])
        ent = chk["entry"]
        matches = (
            (bool(ent.get("possible_trims")) and norm["status"] == "ambiguous")
            or (
                norm["status"] == "resolved"
                and norm.get("trim") == ent.get("trim")
                and (not ent.get("engine") or norm.get("engine") == ent.get("engine"))
                and (not ent.get("body") or norm.get("body") == ent.get("body"))
                and (not ent.get("drive") or not norm.get("drive") or norm.get("drive") == ent.get("drive"))
            )
        )
        if not matches:
            discrepancies += 1
        report_rows.append({
            "search": chk["search"],
            "code": chk["code"],
            "year": chk["year"],
            "rule_trim": ent.get("trim"),
            "rule_drive": ent.get("drive"),
            "rule_body": ent.get("body"),
            "vpic_status": norm["status"],
            "vpic_trim": norm.get("trim"),
            "vpic_raw_trim": norm.get("raw_trim"),
            "vpic_drive": norm.get("drive"),
            "vpic_body": norm.get("body"),
            "matches_rule": matches,
        })

    print(json.dumps({
        "checked_count": len(report_rows),
        "fetched_count": fetched,
        "discrepancies_count": discrepancies,
        "discrepancies": [r for r in report_rows if not r.get("matches_rule")],
    }, ensure_ascii=False, indent=2))
    return 0


def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="NHTSA vPIC fallback VIN validator & rules checker for Auctioneer.")
    p.add_argument("--repo-root", default=str(REPO_ROOT_DEFAULT), help="Path to auctioneer repo root")
    sub = p.add_subparsers(dest="command", required=True)

    sp_dec = sub.add_parser("decode", help="Decode a single VIN via NHTSA vPIC (with optional rules normalization).")
    sp_dec.add_argument("vin", help="17-character VIN")
    sp_dec.add_argument("--year", type=int, help="Optional model year override")
    sp_dec.add_argument("--search", help="Optional search id for rules normalization")
    sp_dec.add_argument("--vpic-mode", choices=("auto", "cache-only"), default="auto")
    sp_dec.add_argument("--refresh", action="store_true", help="Ignore cache and query NHTSA vPIC")
    sp_dec.add_argument("--no-cache-write", action="store_true", help="Do not persist fetched response to state/vpic_cache.json")
    sp_dec.set_defaults(func=_cmd_decode)

    sp_chk = sub.add_parser("check-rules", help="Verify rules/*.yaml vin_map entries against NHTSA vPIC.")
    sp_chk.add_argument("--search", help="Optional single search id to check")
    sp_chk.add_argument("--vpic-mode", choices=("auto", "cache-only"), default="auto")
    sp_chk.add_argument("--refresh", action="store_true", help="Ignore cache and query NHTSA vPIC")
    sp_chk.add_argument("--no-cache-write", action="store_true", help="Do not persist fetched responses to state/vpic_cache.json")
    sp_chk.set_defaults(func=_cmd_check_rules)
    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())
