#!/usr/bin/env python3
"""Deterministic agent-first monitoring CLI for AmberFoundry/auctioneer.

Subcommands:
  plan        Read-only: validate raw search JSON/TSV, run phase-1 filters & registry/cache lookup, emit minimal detail_urls.
  build       Read-only: merge lot details, run full filters/VIN/diff, prepare LF CSV snapshot & cache deltas in build_report.json.
  publish     Single local writer: write snapshot (`snapshots/<search_id>/`), merge state caches, upsert MONITOR facts in registry/, emit modified_files.
  audit       Audit rules, searches, state caches, and historical snapshots (non-breaking on criteria edits).

Exit codes:
  0  Success
  1  Configuration, argument, suspended-search, or runtime error
  2  Incomplete search or lot details collection (All (N) or detail_urls mismatch)
  3  Site blocked / Cloudflare / CAPTCHA challenge (stop immediately)
  4  Site layout error / invalid raw payload
  5  Audit found policy or data errors
"""

from __future__ import annotations

import argparse
import copy
import csv
import io
import json
import math
import re
import sys
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT_DEFAULT = SCRIPT_DIR.parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import domain_rules  # noqa: E402
import mini_yaml  # noqa: E402
import monitor_io  # noqa: E402
import registry as reg  # noqa: E402
import vin_validator  # noqa: E402

EXIT_OK = monitor_io.EXIT_OK
EXIT_ERROR = monitor_io.EXIT_ERROR
EXIT_INCOMPLETE = monitor_io.EXIT_INCOMPLETE
EXIT_BLOCKED = monitor_io.EXIT_BLOCKED
EXIT_LAYOUT = monitor_io.EXIT_LAYOUT
EXIT_AUDIT_FAIL = monitor_io.EXIT_AUDIT_FAIL

SECONDARY_DETAIL_REASONS: set[str] = {
    "new_lot_secondary_damage",
    "secondary_damage_unchecked",
}

SELLER_DETAIL_REASONS: set[str] = {
    "seller_missing_or_unverified",
}

_LOCATION_STATE_SUFFIX_RE = re.compile(r"\([A-Z]{2}\)\s*$")

LEGACY_CSV_COLUMNS = [
    "lot_id",
    "auction",
    "year",
    "trim",
    "vin",
    "mileage_k",
    "mileage_conf",
    "seller",
    "seller_status",
    "sale_doc",
    "export_ok",
    "location",
    "damage",
    "status",
    "est_min_usd",
    "est_max_usd",
    "auction_start_gmt",
    "current_bid_usd",
    "buy_now_usd",
    "url",
]


# ---------------------------------------------------------------------------
# Rule & config loading
# ---------------------------------------------------------------------------

def resolve_model_rules_path(repo_root: Path, raw_ref: str) -> Path:
    return reg.resolve_model_rules_path(repo_root, raw_ref)


def load_configs(repo_root: Path, search_id: str) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    common_path = repo_root / "rules" / "common.yaml"
    search_path = repo_root / "searches" / f"{search_id}.yaml"
    if not common_path.exists():
        raise FileNotFoundError(f"Missing common rules: {common_path}")
    if not search_path.exists():
        raise FileNotFoundError(f"Missing search config: {search_path}")
    common_rules = mini_yaml.load_yaml_file(common_path)
    search_cfg = mini_yaml.load_yaml_file(search_path)
    search_cfg.setdefault("status", "active")
    search_cfg.setdefault("line", search_cfg.get("id") or search_id)
    model_path = resolve_model_rules_path(repo_root, str(search_cfg["model_rules"]))
    if not model_path.exists():
        raise FileNotFoundError(f"Missing model rules: {model_path}")
    model_rules = mini_yaml.load_yaml_file(model_path)
    return common_rules, search_cfg, model_rules


def _check_search_runnable(search_cfg: dict[str, Any], allow_suspended: bool) -> str | None:
    st = str(search_cfg.get("status") or "active")
    if st in ("suspended", "retired") and not allow_suspended:
        return f"Search `{search_cfg.get('id')}` has status `{st}` (pass --allow-suspended to override)."
    return None


# ---------------------------------------------------------------------------
# Deterministic domain helpers (mileage, seller, location, timestamps)
# ---------------------------------------------------------------------------

def round_half_up(value: float) -> int:
    return int(math.floor(value + 0.5))


def normalize_mileage_k(odometer_mi: Any, mileage_k: Any, rounding: str = "nearest") -> int | None:
    if mileage_k is not None and mileage_k != "":
        val = float(mileage_k)
        if rounding == "floor":
            return int(math.floor(val))
        if rounding == "ceil":
            return int(math.ceil(val))
        return round_half_up(val)
    if odometer_mi is not None and odometer_mi != "":
        val = float(odometer_mi) / 1000.0
        if rounding == "floor":
            return int(math.floor(val))
        if rounding == "ceil":
            return int(math.ceil(val))
        return round_half_up(val)
    return None


def compute_mileage_conf(mileage_k: int, params: dict[str, Any]) -> int:
    full = float(params["full"])
    zero = float(params["zero"])
    m = float(params["m"])
    s = float(params["s"])
    v = float(mileage_k)
    if v <= full:
        return 100
    if v >= zero:
        return 0
    l_fn = lambda x: 1.0 / (1.0 + math.exp(s * (x - m)))
    score = (l_fn(v) - l_fn(zero)) / (l_fn(full) - l_fn(zero)) * 100.0
    return int(round(score))


def evaluate_seller(
    seller: str | None,
    seller_approved: bool | None,
    doc_class: str,
    common_rules: dict[str, Any],
) -> dict[str, Any]:
    seller_rules = common_rules.get("seller", {})
    missing_vals = {str(v).strip().lower() for v in seller_rules.get("missing_in_listing_values", ["---", ""])}
    likely_names = {str(v).strip().lower() for v in seller_rules.get("likely_insurance_names", ["No information"])}
    generic_names = {str(v).strip().lower() for v in seller_rules.get("approved_generic_names", ["Insurance Company"])}
    non_insurer_kws = [str(k).lower() for k in seller_rules.get("non_insurer_keywords", [])]

    raw = (seller or "").strip()
    low = raw.lower()

    if low in missing_vals:
        if seller_approved is False:
            return {
                "decision": "exclude",
                "seller_status": "non_insurer",
                "seller_normalized": raw or "---",
                "flags": [],
                "exclude_reason": "seller_not_approved",
            }
        return {
            "decision": "needs_detail",
            "seller_status": "unverified",
            "seller_normalized": "---",
            "flags": ["seller_unverified"],
            "exclude_reason": None,
        }

    if low not in generic_names and low not in likely_names:
        for kw in non_insurer_kws:
            if re.search(rf"\b{re.escape(kw)}\b", low):
                return {
                    "decision": "exclude",
                    "seller_status": "non_insurer",
                    "seller_normalized": raw,
                    "flags": [],
                    "exclude_reason": f"seller_non_insurer:{kw}",
                }

    if seller_approved is False:
        return {
            "decision": "exclude",
            "seller_status": "non_insurer",
            "seller_normalized": raw,
            "flags": [],
            "exclude_reason": "seller_not_approved",
        }

    if low in likely_names:
        if seller_approved is None:
            return {
                "decision": "needs_detail",
                "seller_status": "unverified",
                "seller_normalized": "No information",
                "flags": ["seller_unverified"],
                "exclude_reason": None,
            }
        if seller_approved is not True:
            return {
                "decision": "exclude",
                "seller_status": "non_insurer",
                "seller_normalized": raw,
                "flags": [],
                "exclude_reason": "seller_no_info_not_approved",
            }
        if doc_class == "clean":
            return {
                "decision": "exclude",
                "seller_status": "non_insurer",
                "seller_normalized": raw,
                "flags": [],
                "exclude_reason": "seller_no_info_clean_title",
            }
        flags = ["likely_insurance"]
        if doc_class == "parts_only":
            flags.append("doc_parts_only")
        elif doc_class == "unverified":
            flags.append("doc_unverified")
        return {
            "decision": "keep",
            "seller_status": "likely_insurance",
            "seller_normalized": "No information",
            "flags": flags,
            "exclude_reason": None,
        }

    if seller_approved is None:
        return {
            "decision": "needs_detail",
            "seller_status": "unverified",
            "seller_normalized": raw,
            "flags": ["seller_unverified"],
            "exclude_reason": None,
        }

    flags = []
    if doc_class == "clean":
        flags.append("check_doc")
    elif doc_class == "parts_only":
        flags.append("doc_parts_only")
    elif doc_class == "unverified":
        flags.append("doc_unverified")

    return {
        "decision": "keep",
        "seller_status": "insurer",
        "seller_normalized": raw,
        "flags": flags,
        "exclude_reason": None,
    }


def _seller_name_sets(common_rules: dict[str, Any]) -> tuple[set[str], set[str], set[str]]:
    seller_rules = common_rules.get("seller") or {}
    missing_vals = {str(v).strip().lower() for v in seller_rules.get("missing_in_listing_values", ["---", "", "N/A", "null"])}
    likely_names = {str(v).strip().lower() for v in seller_rules.get("likely_insurance_names", ["No information"])}
    generic_names = {str(v).strip().lower() for v in seller_rules.get("approved_generic_names", ["Insurance Company"])}
    return missing_vals, likely_names, generic_names


def _is_truncated_location(loc: str | None) -> bool:
    s = (loc or "").strip()
    if not s or s in ("---", "—", "-", "N/A", "null", "none"):
        return True
    return ("..." in s) or ("…" in s) or s.endswith("..")


def _choose_best_location(
    detail_loc: str | None,
    raw_loc: str | None,
    cached_loc: str | None,
) -> str:
    """Prefer full non-truncated locations over truncated (`...`) or missing ones."""
    cands = [
        (detail_loc or "").strip(),
        (raw_loc or "").strip(),
        (cached_loc or "").strip(),
    ]
    non_empty = [c for c in cands if c and c not in ("---", "—", "-", "N/A", "null", "none")]
    if not non_empty:
        return ""
    for c in non_empty:
        if not _is_truncated_location(c) and _LOCATION_STATE_SUFFIX_RE.search(c):
            return c
    for c in non_empty:
        if not _is_truncated_location(c):
            return c
    return non_empty[0]


def _pick_newer_iso(old_iso: str | None, new_iso: str | None) -> str | None:
    """Return the chronologically later ISO timestamp (preserves monotonic timestamps)."""
    if not old_iso:
        return new_iso
    if not new_iso:
        return old_iso
    old_p = reg.parse_gmt_datetime(old_iso)
    new_p = reg.parse_gmt_datetime(new_iso)
    if old_p is None:
        return new_iso
    if new_p is None:
        return old_iso
    return new_iso if new_p[0] >= old_p[0] else old_iso


def _is_older_iso(candidate_iso: str | None, reference_iso: str | None) -> bool:
    """Return True iff `candidate_iso` is strictly chronologically earlier than `reference_iso`."""
    if not candidate_iso or not reference_iso:
        return False
    cand_p = reg.parse_gmt_datetime(candidate_iso)
    ref_p = reg.parse_gmt_datetime(reference_iso)
    if cand_p is None or ref_p is None:
        return False
    return cand_p[0] < ref_p[0]


def _is_new_auction_round(
    old_state: str | None,
    prev_events: list[Any],
    incoming_event_gmt: str | None,
    observed_at: str | None,
) -> bool:
    """Return True iff `incoming_event_gmt` starts a genuinely new auction round."""
    if not incoming_event_gmt or not observed_at:
        return False
    if not reg.is_new_future_round(prev_events, incoming_event_gmt, observed_at):
        return False
    has_prev_event = any(reg.parse_gmt_datetime(ev) is not None for ev in prev_events)
    if has_prev_event:
        return True
    old_st = (old_state or "").strip().lower()
    return old_st in ("not_sold", "pending_result", "counteroffer", "refused")


def format_damage_combined(loss_type: str | None, primary_damage: str | None) -> str:
    loss = (loss_type or "").strip()
    prim = (primary_damage or "").strip()
    if loss and prim and loss.lower() not in prim.lower():
        return f"{loss} | {prim}"
    return prim or loss or "No information"


# ---------------------------------------------------------------------------
# SSOT Registry index & state cache helpers
# ---------------------------------------------------------------------------

def load_excluded_lots_cache(cache_path: Path) -> dict[str, Any]:
    if not cache_path.exists():
        return {"schema_version": 1, "updated_at": None, "lots": {}}
    return json.loads(cache_path.read_text(encoding="utf-8"))


def save_excluded_lots_cache(cache_path: Path, cache: dict[str, Any]) -> None:
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    cache_path.write_text(format_excluded_lots_cache(cache), encoding="utf-8", newline="\n")


def format_excluded_lots_cache(cache: dict[str, Any]) -> str:
    ordered = {
        "schema_version": cache.get("schema_version", 1),
        "updated_at": reg.utc_now_iso(),
        "lots": dict(sorted((cache.get("lots") or {}).items())),
    }
    return json.dumps(ordered, ensure_ascii=False, indent=2) + "\n"


def load_monitor_runs_cache(cache_path: Path) -> dict[str, Any]:
    if not cache_path.exists():
        return {"schema_version": 1, "updated_at": None, "runs": {}}
    return json.loads(cache_path.read_text(encoding="utf-8"))


def format_monitor_runs_cache(cache: dict[str, Any]) -> str:
    ordered = {
        "schema_version": int(cache.get("schema_version", 1)),
        "updated_at": reg.utc_now_iso(),
        "runs": dict(sorted((cache.get("runs") or {}).items())),
    }
    return json.dumps(ordered, ensure_ascii=False, indent=2) + "\n"


def _passport_field_rank(provenance: dict[str, Any], field: str) -> int:
    entry = provenance.get(field)
    if isinstance(entry, dict):
        return reg.VEHICLE_SOURCE_RANK.get(str(entry.get("source") or ""), 0)
    return 0


def _apply_vehicle_passport_override(
    decoded: dict[str, Any],
    passport: dict[str, Any] | None,
    model_rules: dict[str, Any],
    *,
    line: str | None = None,
) -> dict[str, Any]:
    """Reuse an already-verified vehicle passport (trim/body/drive/engine) from registry/vehicles/.

    Enforces monotonic precedence using `reg.VEHICLE_SOURCE_RANK`:
      - skips passports belonging to a different model `line`;
      - applies `passport.trim` when `decoded["unknown_vin"]` is True OR when
        `passport.provenance.trim` has strictly higher rank than the current decode;
      - applies `passport.{engine,body,drive}` when missing/unknown OR strictly higher rank.
    """
    if not passport or not decoded.get("valid"):
        return decoded
    if line and passport.get("line") and str(passport.get("line")) != str(line):
        return decoded

    p_prov = passport.get("provenance") if isinstance(passport.get("provenance"), dict) else {}
    decode_prov = reg.decode_source_to_provenance(decoded.get("decode_source"), decoded.get("confidence"))
    decode_rank = reg.VEHICLE_SOURCE_RANK.get(decode_prov, 0)

    p_trim = str(passport.get("trim") or "").strip()
    p_trim_valid = bool(p_trim) and p_trim.lower() != "unknown"
    p_trim_rank = _passport_field_rank(p_prov, "trim")

    updated = dict(decoded)
    updated["warnings"] = list(decoded.get("warnings") or [])
    trim_fmt = str(model_rules.get("trim_format", "{trim}"))

    changed_trim_or_engine = False
    for fld in ("engine", "body", "drive"):
        p_val = passport.get(fld)
        if p_val in (None, "") or str(p_val).strip().lower() == "unknown":
            continue
        p_val_s = str(p_val).strip()
        cur_val = updated.get(fld)
        cur_missing = cur_val in (None, "") or str(cur_val).strip().lower() == "unknown"
        if cur_missing or _passport_field_rank(p_prov, fld) > decode_rank:
            if updated.get(fld) != p_val_s:
                updated[fld] = p_val_s
                if fld == "engine":
                    changed_trim_or_engine = True

    if p_trim_valid and (decoded.get("unknown_vin") or p_trim_rank > decode_rank):
        rule_note = decoded.get("rule_note_warning")
        updated.update({
            "trim": p_trim,
            "formatted_trim": trim_fmt.format(trim=p_trim, engine=updated.get("engine") or "").strip(),
            "confidence": "passport",
            "decode_source": "vehicle_passport",
            "unknown_vin": False,
            "rule_note_warning": None,
            "warnings": [
                w
                for w in updated["warnings"]
                if "отсутствует в таблице правил" not in w
                and "низкую/неизвестную уверенность" not in w
                and (not rule_note or w != rule_note)
            ],
        })
        return updated

    if changed_trim_or_engine and updated.get("trim") not in (None, "", "unknown"):
        updated["formatted_trim"] = trim_fmt.format(
            trim=updated["trim"],
            engine=updated.get("engine") or "",
        ).strip()
    return updated


def load_registry_index(repo_root: Path) -> dict[str, Any]:
    """Build known-lots, known-VINs, vehicle passports, and verified-facts lookup from registry/ + excluded_lots.json."""
    lots_map = reg.load_all_lots(repo_root)
    vehicles_map = reg.load_all_vehicles(repo_root)
    excl_cache = load_excluded_lots_cache(repo_root / "state" / "excluded_lots.json")

    vehicle_passports: dict[str, dict[str, Any]] = {}
    for vin_k, vobj in vehicles_map.items():
        veh = vobj.get("vehicle") or {}
        vehicle_passports[str(vin_k).upper()] = {
            "line": vobj.get("line"),
            "year": veh.get("year"),
            "manufacture_year": veh.get("manufacture_year"),
            "manufacture_date_raw": veh.get("manufacture_date_raw"),
            "trim": veh.get("trim"),
            "engine": veh.get("engine"),
            "body": veh.get("body"),
            "drive": veh.get("drive"),
            "provenance": vobj.get("provenance") or {},
        }

    facts: dict[str, dict[str, Any]] = {}
    for lid, entry in (excl_cache.get("lots") or {}).items():
        facts[lid] = dict(entry)

    lots_seen: dict[str, dict[str, Any]] = {}
    vins_seen: dict[str, list[dict[str, Any]]] = defaultdict(list)

    for lid, lot in lots_map.items():
        vin = str(lot["vin"]).upper()
        lst = lot.get("listing") or {}
        info = {
            "lot_id": lid,
            "vin": vin,
            "line": lot.get("line"),
            "auction_state": lot.get("auction_state") or "upcoming",
            "decision": lot.get("decision") or "new",
            "decision_reason": lot.get("decision_reason"),
        }
        lots_seen[lid] = info
        vins_seen[vin].append(info)
        prev_excl = facts.get(lid) or {}
        reg_fact: dict[str, Any] = {
            "vin": vin,
            "seller": lst.get("seller"),
            "seller_approved": lst.get("seller_approved"),
            "seller_status": lst.get("seller_status"),
            "sale_doc": lst.get("sale_doc"),
            "export_ok": lst.get("export_ok"),
            "location": lst.get("location"),
            "est_min_usd": lst.get("est_min_usd"),
            "est_max_usd": lst.get("est_max_usd"),
            "auction_start_gmt": lst.get("auction_start_gmt"),
            "current_bid_usd": lst.get("current_bid_usd"),
            "auction_state": lot.get("auction_state"),
            "secondary_damage": lst.get("secondary_damage"),
            "secondary_checked": bool(lst.get("secondary_checked", False)),
            "airbags": lst.get("airbags"),
            "keys": lst.get("keys"),
            "odometer_status": lst.get("odometer_status"),
            "_reg_seller_status": lst.get("seller_status"),
            "_reg_secondary_checked": bool(lst.get("secondary_checked", False)),
            "_reg_secondary_damage": lst.get("secondary_damage"),
        }
        if not reg_fact["secondary_checked"] and prev_excl.get("secondary_checked"):
            reg_fact["secondary_damage"] = prev_excl.get("secondary_damage")
            reg_fact["secondary_checked"] = True
            if prev_excl.get("loss_type"):
                reg_fact["loss_type"] = prev_excl.get("loss_type")
        if (
            reg_fact.get("seller_status") in (None, "", "unverified")
            and prev_excl.get("seller_status") in ("insurer", "likely_insurance", "non_insurer")
        ):
            reg_fact["seller"] = prev_excl.get("seller")
            reg_fact["seller_approved"] = prev_excl.get("seller_approved")
            reg_fact["seller_status"] = prev_excl.get("seller_status")
        if prev_excl.get("loss_type") and not reg_fact.get("loss_type"):
            reg_fact["loss_type"] = prev_excl.get("loss_type")
        facts[lid] = reg_fact

    return {
        "lots": lots_seen,
        "vins": dict(vins_seen),
        "vehicle_passports": vehicle_passports,
        "facts": facts,
        "excluded_cache": excl_cache,
    }


def latest_snapshot_path(repo_root: Path, search_id: str) -> Path | None:
    snap_dir = repo_root / "snapshots" / search_id
    if not snap_dir.exists():
        return None
    files = sorted(snap_dir.glob("*.csv"))
    return files[-1] if files else None


def load_snapshot_csv(path: Path) -> list[dict[str, str]]:
    with path.open("r", encoding="utf-8", newline="") as f:
        return list(csv.DictReader(f))


# ---------------------------------------------------------------------------
# Core evaluation pipeline (shared by `plan` and `build`)
# ---------------------------------------------------------------------------

def _prepare_lot_candidates(
    dedup_raw: dict[str, dict[str, Any]],
    details_map: dict[str, dict[str, Any]],
    not_found_ids: set[str],
    facts_map: dict[str, dict[str, Any]],
    vehicle_passports: dict[str, dict[str, Any]],
    model_rules: dict[str, Any],
    search_line: str,
    vpic_mode: str,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], Counter[str], dict[str, str], list[dict[str, Any]]]:
    prepared: list[dict[str, Any]] = []
    vpic_candidates: list[dict[str, Any]] = []
    funnel: Counter[str] = Counter()
    excluded_by_lot: dict[str, str] = {}
    invalid_vin_rows: list[dict[str, Any]] = []

    for lot_id in sorted(dedup_raw.keys()):
        if lot_id in not_found_ids:
            funnel["detail_not_found"] += 1
            excluded_by_lot[lot_id] = "detail_not_found"
            continue
        item = dedup_raw[lot_id]
        detail = details_map.get(lot_id) if details_map.get(lot_id, {}).get("status") == "ok" else None
        cached = facts_map.get(lot_id)

        vin = ((detail or {}).get("vin") or item.get("vin") or "").strip().upper()
        auction = item.get("auction") or ("IAAI" if lot_id.startswith("0-") else "Copart")
        url = (detail or {}).get("url") or item.get("url") or f"https://bid.cars/en/lot/{lot_id}"
        hp = item.get("horsepower")

        decoded_raw = domain_rules.decode_vin(vin, model_rules, horsepower=hp)
        if not decoded_raw["valid"]:
            funnel["invalid_vin"] += 1
            excluded_by_lot[lot_id] = "invalid_vin"
            invalid_vin_rows.append({
                "lot_id": lot_id,
                "vin": vin,
                "reason": (decoded_raw.get("warnings") or ["Некорректный формат VIN"])[0],
            })
            continue

        decoded = _apply_vehicle_passport_override(
            decoded_raw,
            vehicle_passports.get(vin),
            model_rules,
            line=search_line,
        )

        item_year = item.get("year")
        vin_year = decoded.get("year_from_vin")
        vin_year_mismatch = False
        if item_year is not None and vin_year is not None and int(item_year) != int(vin_year):
            vin_year_mismatch = True
            decoded["warnings"] = list(decoded.get("warnings") or [])
            decoded["warnings"].append(
                f"Конфликт года выпуска: в выдаче указан `{int(item_year)}`, но по VIN (10-й символ) "
                f"модельный год `{int(vin_year)}` (использован год из VIN)."
            )
            year = int(vin_year)
        else:
            year = vin_year if vin_year is not None else item_year

        need_vpic, trigger_reason = vin_validator.needs_vpic_fallback(decoded)
        if need_vpic and vpic_mode != "off":
            vpic_candidates.append({
                "lot_id": lot_id,
                "vin": vin,
                "year": year,
                "horsepower": hp,
                "decoded": decoded,
                "trigger_reason": trigger_reason,
            })

        prepared.append({
            "lot_id": lot_id,
            "item": item,
            "detail": detail,
            "cached": cached,
            "vin": vin,
            "auction": auction,
            "url": url,
            "hp": hp,
            "year": year,
            "vin_year_mismatch": vin_year_mismatch,
            "decoded": decoded,
            "decoded_raw": decoded_raw,
        })

    return prepared, vpic_candidates, funnel, excluded_by_lot, invalid_vin_rows


def _resolve_effective_seller(
    item: dict[str, Any],
    detail: dict[str, Any] | None,
    cached: dict[str, Any] | None,
    seller_missing_vals: set[str],
    seller_likely_names: set[str],
    seller_generic_names: set[str],
) -> tuple[Any, Any, bool]:
    raw_seller = (item.get("seller") or "").strip()
    raw_seller_low = raw_seller.lower()
    raw_approved = item.get("seller_approved")
    cached_seller_str = str((cached or {}).get("seller") or "").strip()
    cached_is_named_insurer = bool(
        cached
        and cached.get("seller_status") == "insurer"
        and cached_seller_str
        and cached_seller_str.lower() not in (seller_missing_vals | seller_likely_names | seller_generic_names)
    )
    raw_is_missing_or_generic = (
        raw_seller_low in seller_missing_vals
        or raw_seller_low in seller_likely_names
        or raw_seller_low in seller_generic_names
    )
    if detail and (detail.get("seller") is not None or detail.get("seller_approved") is not None):
        eff_s = detail.get("seller") if detail.get("seller") is not None else raw_seller
        eff_a = detail.get("seller_approved") if detail.get("seller_approved") is not None else raw_approved
        return eff_s, eff_a, False
    if cached_is_named_insurer and raw_is_missing_or_generic:
        return cached.get("seller"), cached.get("seller_approved"), True
    if raw_seller and raw_seller_low not in seller_missing_vals and raw_approved is not None:
        return raw_seller, raw_approved, False
    if cached and cached.get("seller_status") in ("insurer", "likely_insurance", "non_insurer"):
        return cached.get("seller"), cached.get("seller_approved"), True
    return raw_seller, raw_approved, False


def _resolve_lot_mileage_k(item: dict[str, Any], detail: dict[str, Any] | None, rounding: str) -> int | None:
    detail_odo_mi = detail.get("odometer_mi") if detail else None
    detail_mk = detail.get("mileage_k") if detail else None
    item_odo_mi = item.get("odometer_mi")
    item_mk = item.get("mileage_k")
    if detail_odo_mi is not None and detail_odo_mi != "":
        return normalize_mileage_k(detail_odo_mi, None, rounding=rounding)
    if detail_mk is not None and detail_mk != "":
        return normalize_mileage_k(None, detail_mk, rounding=rounding)
    if item_odo_mi is not None and item_odo_mi != "":
        return normalize_mileage_k(item_odo_mi, None, rounding=rounding)
    return normalize_mileage_k(None, item_mk, rounding=rounding)


def _resolve_lot_damage_and_docs(
    item: dict[str, Any],
    detail: dict[str, Any] | None,
    cached: dict[str, Any] | None,
    common_rules: dict[str, Any],
) -> dict[str, Any]:
    loss_type = (detail or {}).get("loss_type") or item.get("loss_type") or (cached or {}).get("loss_type")
    raw_damage = str(item.get("damage") or "").strip()
    if not loss_type and detail and detail.get("primary_damage") and "|" in raw_damage:
        raw_loss_prefix = raw_damage.split("|", 1)[0].strip()
        if raw_loss_prefix:
            loss_type = raw_loss_prefix
    primary_damage = (detail or {}).get("primary_damage") or item.get("primary_damage") or item.get("damage")
    secondary_damage = (
        (detail or {}).get("secondary_damage")
        if detail and detail.get("secondary_damage") is not None
        else (
            item.get("secondary_damage")
            if item.get("secondary_damage") is not None
            else (cached or {}).get("secondary_damage")
        )
    )
    secondary_checked = bool(
        (detail and detail.get("secondary_damage") is not None)
        or (item.get("secondary_damage") is not None)
        or (cached and cached.get("secondary_checked"))
    )
    sale_doc = (detail or {}).get("sale_doc") or item.get("sale_doc") or (cached or {}).get("sale_doc") or ""
    export_ok_bool = (
        detail.get("export_ok")
        if detail and detail.get("export_ok") is not None
        else (
            item.get("export_ok")
            if item.get("export_ok") is not None
            else (cached or {}).get("export_ok")
        )
    )
    doc_class = domain_rules.classify_sale_doc(sale_doc, common_rules)
    damage_from_detail = bool(detail is not None and (detail.get("secondary_damage") is not None or detail.get("loss_type") is not None))
    return {
        "loss_type": loss_type,
        "primary_damage": primary_damage,
        "secondary_damage": secondary_damage,
        "secondary_checked": secondary_checked,
        "sale_doc": sale_doc,
        "export_ok_bool": export_ok_bool,
        "doc_class": doc_class,
        "damage_from_detail": damage_from_detail,
    }


def _make_excluded_lot_outcome(
    *,
    vin: str,
    reason: str,
    cached_hit: bool,
    seller_val: Any,
    seller_approved: Any,
    seller_status: Any,
    dmg_docs: dict[str, Any],
    from_detail: bool,
    seller_from_detail: bool,
) -> dict[str, Any]:
    return {
        "outcome": "exclude",
        "reason": reason,
        "cached_hit": cached_hit,
        "excluded_detail_eval": {
            "vin": vin,
            "reason": reason,
            "seller": seller_val,
            "seller_approved": seller_approved,
            "seller_status": seller_status,
            "sale_doc": dmg_docs["sale_doc"] or None,
            "export_ok": dmg_docs["export_ok_bool"],
            "loss_type": dmg_docs["loss_type"],
            "damage": format_damage_combined(dmg_docs["loss_type"], dmg_docs["primary_damage"]),
            "secondary_damage": dmg_docs["secondary_damage"],
            "secondary_checked": dmg_docs["secondary_checked"],
            "from_detail": from_detail,
            "seller_from_detail": seller_from_detail,
            "damage_from_detail": dmg_docs["damage_from_detail"],
        },
    }


def _resolve_lot_novelty_and_detail_needs(
    *,
    lot_id: str,
    vin: str,
    url: str,
    known_lots: dict[str, dict[str, Any]],
    known_vins: dict[str, list[dict[str, Any]]],
    seller_policy: str,
    seller_eval: dict[str, Any],
    detail: dict[str, Any] | None,
    secondary_checked: bool,
) -> dict[str, Any]:
    lot_known = known_lots.get(lot_id)
    vin_siblings = [h for h in known_vins.get(vin, []) if h.get("lot_id") != lot_id]
    is_new_lot = lot_known is None
    is_rejected_lot = lot_known is not None and lot_known.get("decision") == "rejected"
    is_final_lot = lot_known is not None and lot_known.get("auction_state") in reg.FINAL_AUCTION_STATES
    is_relist = is_new_lot and bool(vin_siblings)

    relist_info = None
    if is_relist:
        relist_info = {
            "lot_id": lot_id,
            "vin": vin,
            "previous_lots": [
                {
                    "lot_id": h.get("lot_id"),
                    "auction_state": h.get("auction_state"),
                    "decision": h.get("decision"),
                    "decision_reason": h.get("decision_reason"),
                }
                for h in vin_siblings
            ],
        }

    detail_seller_verified = bool(detail is not None and detail.get("seller_approved") is not None)
    needs_reasons: list[str] = []
    if not is_rejected_lot and not is_final_lot:
        if seller_policy == "insurance_only" and seller_eval["decision"] == "needs_detail" and not detail_seller_verified:
            needs_reasons.append("seller_missing_or_unverified")
        if not secondary_checked:
            needs_reasons.append("new_lot_secondary_damage" if is_new_lot else "secondary_damage_unchecked")

    detail_url_entry = (
        {"lot_id": lot_id, "vin": vin, "url": url, "reasons": needs_reasons}
        if needs_reasons
        else None
    )
    return {
        "is_new_lot": is_new_lot,
        "is_rejected_lot": is_rejected_lot,
        "is_relist": is_relist,
        "relist_info": relist_info,
        "detail_url_entry": detail_url_entry,
    }


def _resolve_lot_market_fields(
    *,
    lot_id: str,
    vin: str,
    item: dict[str, Any],
    detail: dict[str, Any] | None,
    cached: dict[str, Any] | None,
    observed_at: str | None,
) -> dict[str, Any]:
    odometer_status = (detail or {}).get("odometer_status") or item.get("odometer_status") or (cached or {}).get("odometer_status")
    vehicle_status = (
        (detail or {}).get("vehicle_status")
        or item.get("vehicle_status")
        or item.get("status")
        or "No information"
    )
    detail_sale_status = (detail or {}).get("sale_status")
    sale_status = (
        detail_sale_status
        if detail_sale_status and detail_sale_status != "unknown"
        else (item.get("sale_status") or "unknown")
    )
    raw_current_bid = (
        detail.get("current_bid_usd")
        if detail and detail.get("current_bid_usd") is not None
        else item.get("current_bid_usd")
    )
    buy_now = (
        detail.get("buy_now_usd")
        if detail and detail.get("buy_now_usd") is not None
        else item.get("buy_now_usd")
    )
    unparsed_start = (detail or {}).get("_unparsed_auction_start") or item.get("_unparsed_auction_start")
    parsed_start = (detail or {}).get("auction_start_gmt") or item.get("auction_start_gmt")
    unparsed_date_row = None
    if not parsed_start and unparsed_start:
        unparsed_date_row = {"lot_id": lot_id, "vin": vin, "raw_auction_start": unparsed_start}
        auction_start = (cached or {}).get("auction_start_gmt") or ""
    else:
        auction_start = parsed_start or ""

    current_bid_explicit = raw_current_bid is not None
    if current_bid_explicit:
        current_bid: int | None = int(raw_current_bid)
    elif (
        cached
        and cached.get("current_bid_usd") is not None
        and not _is_new_auction_round(
            cached.get("auction_state"),
            [cached.get("auction_start_gmt")],
            auction_start or None,
            observed_at,
        )
    ):
        current_bid = int(cached["current_bid_usd"])
    else:
        current_bid = None

    est_min_val = item.get("est_min_usd") if item.get("est_min_usd") is not None else (cached or {}).get("est_min_usd")
    est_max_val = item.get("est_max_usd") if item.get("est_max_usd") is not None else (cached or {}).get("est_max_usd")
    eff_location = _choose_best_location(
        (detail or {}).get("location"),
        item.get("location"),
        (cached or {}).get("location"),
    )
    return {
        "odometer_status": odometer_status,
        "vehicle_status": vehicle_status,
        "sale_status": sale_status,
        "current_bid": current_bid,
        "current_bid_explicit": current_bid_explicit,
        "buy_now": buy_now,
        "auction_start": auction_start,
        "unparsed_date_row": unparsed_date_row,
        "est_min_val": est_min_val,
        "est_max_val": est_max_val,
        "eff_location": eff_location,
    }


def _collect_lot_flags(
    *,
    seller_eval: dict[str, Any],
    decoded: dict[str, Any],
    vin_year_mismatch: bool,
    mileage_k: int,
    odometer_status: str | None,
    suspicious_odo: set[str],
    secondary_checked: bool,
    combined_damage: str,
    secondary_damage: Any,
    common_rules: dict[str, Any],
) -> list[str]:
    flags = list(seller_eval["flags"])
    if decoded["unknown_vin"]:
        flags.append("unknown_vin")
    if decoded["vin_power_mismatch"]:
        flags.append("vin_power_mismatch")
    if vin_year_mismatch:
        flags.append("vin_year_mismatch")
    if mileage_k == 0:
        flags.append("mileage_zero")
    if odometer_status and odometer_status.lower() in suspicious_odo:
        flags.append(f"odometer:{odometer_status}")
    if not secondary_checked:
        flags.append("secondary_unchecked")
    for wkw in common_rules.get("warn_damage_keywords", []):
        if wkw.lower() in combined_damage.lower() or (secondary_damage and wkw.lower() in secondary_damage.lower()):
            flags.append(f"warn_damage:{wkw}")
    return flags


def _assemble_passing_lot_row(
    *,
    entry: dict[str, Any],
    decoded: dict[str, Any],
    mileage_k: int,
    mileage_conf: int,
    seller_eval: dict[str, Any],
    eff_approved: Any,
    dmg_docs: dict[str, Any],
    combined_damage: str,
    novelty: dict[str, Any],
    market: dict[str, Any],
    flags: list[str],
) -> dict[str, Any]:
    item = entry["item"]
    detail = entry["detail"]
    cached = entry["cached"]
    decoded_raw = entry["decoded_raw"]
    year = entry["year"]
    export_ok_bool = dmg_docs["export_ok_bool"]
    secondary_damage = dmg_docs["secondary_damage"]
    return {
        "lot_id": entry["lot_id"],
        "auction": entry["auction"],
        "year": int(year) if year is not None else "",
        "trim": decoded["formatted_trim"],
        "vin": entry["vin"],
        "mileage_k": mileage_k,
        "mileage_conf": mileage_conf,
        "seller": seller_eval["seller_normalized"],
        "seller_status": seller_eval["seller_status"],
        "sale_doc": dmg_docs["sale_doc"],
        "export_ok": "yes" if export_ok_bool is True else ("no" if export_ok_bool is False else "unknown"),
        "location": market["eff_location"],
        "damage": combined_damage,
        "status": market["vehicle_status"],
        "est_min_usd": "" if market["est_min_val"] is None else int(market["est_min_val"]),
        "est_max_usd": "" if market["est_max_val"] is None else int(market["est_max_val"]),
        "auction_start_gmt": market["auction_start"],
        "current_bid_usd": "" if market["current_bid"] is None else int(market["current_bid"]),
        "buy_now_usd": "" if market["buy_now"] is None else int(market["buy_now"]),
        "url": entry["url"],
        "secondary_damage": "" if secondary_damage is None else str(secondary_damage).strip(),
        "sale_status": market["sale_status"],
        "_meta": {
            "is_new_lot": novelty["is_new_lot"],
            "is_relist": novelty["is_relist"],
            "secondary_checked": dmg_docs["secondary_checked"],
            "current_bid_explicit": market["current_bid_explicit"],
            "airbags": (detail or {}).get("airbags") or item.get("airbags") or (cached or {}).get("airbags"),
            "keys": (detail or {}).get("keys") or item.get("keys") or (cached or {}).get("keys"),
            "odometer_status": market["odometer_status"],
            "flags": flags,
            "vin_warnings": decoded["warnings"],
            "doc_class": dmg_docs["doc_class"],
            "seller_approved": eff_approved,
            "canonical_trim": decoded["trim"],
            "canonical_engine": decoded["engine"],
            "body": decoded["body"],
            "drive": decoded["drive"],
            "decode_source": decoded.get("decode_source", "rules"),
            "decode_confidence": decoded.get("confidence", "unknown"),
            "raw_decode_source": decoded_raw.get("decode_source", "rules"),
            "raw_decode_confidence": decoded_raw.get("confidence", "unknown"),
            "raw_canonical_engine": decoded_raw.get("engine"),
            "raw_body": decoded_raw.get("body"),
            "raw_drive": decoded_raw.get("drive"),
        },
    }


def _evaluate_prepared_lot(
    entry: dict[str, Any],
    decoded: dict[str, Any],
    *,
    common_rules: dict[str, Any],
    search_cfg: dict[str, Any],
    known_lots: dict[str, dict[str, Any]],
    known_vins: dict[str, list[dict[str, Any]]],
    rounding: str,
    suspicious_odo: set[str],
    seller_missing_vals: set[str],
    seller_likely_names: set[str],
    seller_generic_names: set[str],
    seller_policy: str,
    observed_at: str | None = None,
) -> dict[str, Any]:
    lot_id, item, detail, cached, vin = entry["lot_id"], entry["item"], entry["detail"], entry["cached"], entry["vin"]

    mileage_k = _resolve_lot_mileage_k(item, detail, rounding)
    if mileage_k is None:
        return {
            "outcome": "exclude",
            "reason": "missing_mileage",
            "missing_mileage_row": {
                "lot_id": lot_id,
                "vin": vin,
                "raw_mileage": (detail or {}).get("odometer") or (detail or {}).get("mileage") or item.get("mileage"),
            },
        }

    veh_excl = domain_rules.check_search_vehicle_filters(decoded, search_cfg, entry["year"], mileage_k)
    if veh_excl:
        return {"outcome": "exclude", "reason": veh_excl}

    dmg_docs = _resolve_lot_damage_and_docs(item, detail, cached, common_rules)
    eff_seller, eff_approved, used_cache_for_seller = _resolve_effective_seller(
        item, detail, cached, seller_missing_vals, seller_likely_names, seller_generic_names
    )
    cached_hit = bool(used_cache_for_seller or (cached and cached.get("secondary_checked") and not detail))
    seller_from_detail = bool(detail is not None and (detail.get("seller") is not None or detail.get("seller_approved") is not None))

    dmg_excl, dmg_reason = domain_rules.check_damage_exclusions(
        dmg_docs["loss_type"], dmg_docs["primary_damage"], dmg_docs["secondary_damage"], common_rules, search_cfg
    )
    seller_eval = evaluate_seller(eff_seller, eff_approved, dmg_docs["doc_class"], common_rules)
    if dmg_excl and dmg_reason:
        return _make_excluded_lot_outcome(
            vin=vin, reason=dmg_reason, cached_hit=cached_hit,
            seller_val=seller_eval["seller_normalized"] if eff_seller else None,
            seller_approved=eff_approved,
            seller_status=seller_eval["seller_status"] if eff_seller else (cached or {}).get("seller_status"),
            dmg_docs=dmg_docs, from_detail=detail is not None, seller_from_detail=seller_from_detail,
        )
    if seller_policy == "insurance_only" and seller_eval["decision"] == "exclude":
        return _make_excluded_lot_outcome(
            vin=vin, reason=seller_eval["exclude_reason"] or "seller_excluded", cached_hit=cached_hit,
            seller_val=seller_eval["seller_normalized"], seller_approved=eff_approved,
            seller_status=seller_eval["seller_status"],
            dmg_docs=dmg_docs, from_detail=detail is not None, seller_from_detail=seller_from_detail,
        )

    novelty = _resolve_lot_novelty_and_detail_needs(
        lot_id=lot_id, vin=vin, url=entry["url"], known_lots=known_lots, known_vins=known_vins,
        seller_policy=seller_policy, seller_eval=seller_eval, detail=detail,
        secondary_checked=dmg_docs["secondary_checked"],
    )
    market = _resolve_lot_market_fields(
        lot_id=lot_id, vin=vin, item=item, detail=detail, cached=cached, observed_at=observed_at
    )
    combined_damage = format_damage_combined(dmg_docs["loss_type"], dmg_docs["primary_damage"])
    flags = _collect_lot_flags(
        seller_eval=seller_eval, decoded=decoded, vin_year_mismatch=bool(entry.get("vin_year_mismatch")),
        mileage_k=mileage_k, odometer_status=market["odometer_status"], suspicious_odo=suspicious_odo,
        secondary_checked=dmg_docs["secondary_checked"], combined_damage=combined_damage,
        secondary_damage=dmg_docs["secondary_damage"], common_rules=common_rules,
    )
    passing_row = _assemble_passing_lot_row(
        entry=entry, decoded=decoded, mileage_k=mileage_k,
        mileage_conf=compute_mileage_conf(mileage_k, search_cfg["mileage_confidence"]),
        seller_eval=seller_eval, eff_approved=eff_approved, dmg_docs=dmg_docs,
        combined_damage=combined_damage, novelty=novelty, market=market, flags=flags,
    )
    return {
        "outcome": "pass",
        "cached_hit": cached_hit,
        "passing_row": passing_row,
        "relist_info": novelty["relist_info"],
        "detail_url_entry": novelty["detail_url_entry"],
        "unverified_seller": (seller_eval["seller_status"] == "unverified" and not novelty["is_rejected_lot"]),
        "unknown_vin_entry": {"lot_id": lot_id, "vin": vin, "code": decoded["code"], "title": item.get("title")} if decoded["unknown_vin"] else None,
        "vin_power_mismatch_entry": {"lot_id": lot_id, "vin": vin, "vin_engine": decoded["engine"], "horsepower": entry["hp"]} if decoded["vin_power_mismatch"] else None,
        "unparsed_date_row": market["unparsed_date_row"],
    }


def evaluate_lots(
    raw: dict[str, Any],
    common_rules: dict[str, Any],
    search_cfg: dict[str, Any],
    model_rules: dict[str, Any],
    registry_index: dict[str, Any],
    details_map: dict[str, dict[str, Any]] | None = None,
    details_not_found_ids: set[str] | None = None,
    *,
    vpic_mode: str = "off",
    vpic_cache_path: Path | None = None,
    vpic_overlay_entries: dict[str, Any] | None = None,
    vpic_refresh: bool = False,
    vpic_save_cache: bool | None = None,
    vpic_fetcher: Any = None,
) -> dict[str, Any]:
    details_map = details_map or {}
    not_found_ids = {str(x).strip() for x in (details_not_found_ids or set()) if str(x).strip()}
    facts_map = registry_index.get("facts") or {}
    known_lots = registry_index.get("lots") or {}
    known_vins = registry_index.get("vins") or {}
    vehicle_passports = registry_index.get("vehicle_passports") or {}
    rounding = str((common_rules.get("mileage") or {}).get("rounding", "nearest"))
    suspicious_odo = {s.lower() for s in (common_rules.get("mileage") or {}).get("suspicious_odometer_statuses", [])}
    seller_missing_vals, seller_likely_names, seller_generic_names = _seller_name_sets(common_rules)
    seller_policy = str(search_cfg.get("seller") or "insurance_only").strip().lower()
    search_line = str(search_cfg.get("line") or "")

    dedup_raw: dict[str, dict[str, Any]] = {}
    for item in raw.get("lots") or []:
        lid = str(item.get("lot_id") or "").strip()
        if lid and lid not in dedup_raw:
            dedup_raw[lid] = item

    # Pass 1: local VIN decoding + collection of fallback candidates for NHTSA vPIC
    prepared, vpic_candidates, funnel, excluded_by_lot, invalid_vin_rows = _prepare_lot_candidates(
        dedup_raw, details_map, not_found_ids, facts_map, vehicle_passports, model_rules, search_line, vpic_mode
    )

    # Pass 2: batched NHTSA vPIC fallback (cache-first, zero calls for known high/medium rules)
    do_save_vpic = (vpic_mode == "auto") if vpic_save_cache is None else bool(vpic_save_cache)
    vpic_out = vin_validator.resolve_batch_for_lots(
        vpic_candidates,
        model_rules,
        mode=vpic_mode,
        cache_path=vpic_cache_path,
        overlay_entries=vpic_overlay_entries,
        refresh=vpic_refresh,
        save_cache=do_save_vpic,
        fetcher=vpic_fetcher,
    )
    resolved_by_lot = vpic_out["resolved_by_lot"]

    # Pass 3: full filtering & enrichment using merged VIN decodes
    excluded_details_eval: dict[str, dict[str, Any]] = {}
    missing_mileage_rows: list[dict[str, Any]] = []
    unparsed_date_rows: list[dict[str, Any]] = []
    passing: list[dict[str, Any]] = []
    detail_urls: list[dict[str, Any]] = []
    cached_hits = 0
    relisted_lots: list[dict[str, Any]] = []
    unknown_vin_codes: list[dict[str, Any]] = []
    vin_power_mismatches: list[dict[str, Any]] = []
    unverified_sellers: list[str] = []

    for entry in prepared:
        lot_id = entry["lot_id"]
        res = _evaluate_prepared_lot(
            entry,
            resolved_by_lot.get(lot_id, entry["decoded"]),
            common_rules=common_rules,
            search_cfg=search_cfg,
            known_lots=known_lots,
            known_vins=known_vins,
            rounding=rounding,
            suspicious_odo=suspicious_odo,
            seller_missing_vals=seller_missing_vals,
            seller_likely_names=seller_likely_names,
            seller_generic_names=seller_generic_names,
            seller_policy=seller_policy,
            observed_at=raw.get("observed_at"),
        )
        if res.get("cached_hit"):
            cached_hits += 1
        if res["outcome"] == "exclude":
            reason = res["reason"]
            funnel[reason] += 1
            excluded_by_lot[lot_id] = reason
            if res.get("missing_mileage_row") is not None:
                missing_mileage_rows.append(res["missing_mileage_row"])
            if res.get("excluded_detail_eval") is not None:
                excluded_details_eval[lot_id] = res["excluded_detail_eval"]
            continue

        passing.append(res["passing_row"])
        if res["relist_info"] is not None:
            relisted_lots.append(res["relist_info"])
        if res["detail_url_entry"] is not None:
            detail_urls.append(res["detail_url_entry"])
        if res["unverified_seller"]:
            unverified_sellers.append(lot_id)
        if res["unknown_vin_entry"] is not None:
            unknown_vin_codes.append(res["unknown_vin_entry"])
        if res["vin_power_mismatch_entry"] is not None:
            vin_power_mismatches.append(res["vin_power_mismatch_entry"])
        if res["unparsed_date_row"] is not None:
            unparsed_date_rows.append(res["unparsed_date_row"])

    return {
        "total_raw": len(dedup_raw),
        "passed_count": len(passing),
        "excluded_by_reason": dict(sorted(funnel.items())),
        "excluded_by_lot": excluded_by_lot,
        "excluded_details_eval": excluded_details_eval,
        "invalid_vin_rows": invalid_vin_rows,
        "missing_mileage_rows": missing_mileage_rows,
        "unparsed_date_rows": unparsed_date_rows,
        "cached_hits": cached_hits,
        "detail_urls": detail_urls,
        "passing": passing,
        "raw_lot_ids": sorted(dedup_raw.keys()),
        "relisted_lots": relisted_lots,
        "unknown_vin_codes": unknown_vin_codes,
        "vin_power_mismatches": vin_power_mismatches,
        "unverified_sellers": unverified_sellers,
        "vpic_cache_hits": vpic_out["cache_hits"],
        "vpic_fetched_count": vpic_out["fetched_count"],
        "vpic_resolutions": vpic_out["vpic_resolutions"],
        "vpic_rule_suggestions": vpic_out["vpic_rule_suggestions"],
        "vpic_warnings": vpic_out["vpic_warnings"],
        "_pending_vpic_cache": vpic_out.get("pending_cache"),
    }


def compute_snapshot_diff(
    prev_rows: list[dict[str, str]],
    curr_rows: list[dict[str, Any]],
) -> dict[str, Any]:
    prev_by_id = {r["lot_id"]: r for r in prev_rows}
    curr_by_id = {r["lot_id"]: r for r in curr_rows}

    new_ids = sorted(set(curr_by_id) - set(prev_by_id))
    disappeared_ids = sorted(set(prev_by_id) - set(curr_by_id))
    common_ids = sorted(set(prev_by_id) & set(curr_by_id))

    changed: list[dict[str, Any]] = []
    tracked_fields = ("auction_start_gmt", "buy_now_usd", "current_bid_usd", "sale_status", "seller_status")
    for lid in common_ids:
        p = prev_by_id[lid]
        c = curr_by_id[lid]
        diffs: dict[str, dict[str, str]] = {}
        for fld in tracked_fields:
            pv = str(p.get(fld, "")).strip()
            cv = str(c.get(fld, "")).strip()
            if fld == "sale_status" and fld not in p:
                continue
            if pv != cv:
                diffs[fld] = {"from": pv, "to": cv}
        if diffs:
            changed.append({"lot_id": lid, "vin": c["vin"], "changes": diffs})

    disappeared = [
        {
            "lot_id": lid,
            "vin": prev_by_id[lid].get("vin", ""),
            "trim": prev_by_id[lid].get("trim", ""),
            "last_auction_start_gmt": prev_by_id[lid].get("auction_start_gmt", ""),
            "last_bid_usd": prev_by_id[lid].get("current_bid_usd", ""),
        }
        for lid in disappeared_ids
    ]

    return {
        "new_in_snapshot": new_ids,
        "disappeared_lots": disappeared,
        "changed_lots": changed,
    }


def _map_sale_status_to_auction_state(sale_status: str | None) -> str | None:
    s = (sale_status or "").strip().lower()
    if s == "upcoming":
        return "upcoming"
    if s == "live":
        return "live"
    if s == "sold":
        return "sold"
    if s in ("on_approval", "ended", "archived"):
        return "pending_result"
    return None


def _build_listing_open_questions(lot: dict[str, Any], common_rules: dict[str, Any]) -> list[str]:
    meta = lot.get("_meta") or {}
    flags = set(meta.get("flags") or [])
    questions: list[str] = []
    if lot["seller_status"] == "likely_insurance":
        questions.append("Продавец «No information» с голубой галочкой (`seller: likely_insurance`) — проверить историю.")
    elif lot["seller_status"] == "unverified":
        questions.append("Продавец не подтверждён (`seller_status: unverified`) — проверить страницу лота.")
    if int(lot["mileage_conf"]) < 100:
        questions.append(f"Уверенность по пробегу {lot['mileage_conf']}% ({lot['mileage_k']}k mi).")
    if "mileage_zero" in flags:
        questions.append("Пробег указан как `0k mi` — проверить достоверность одометра.")
    if meta.get("odometer_status") and any(f.startswith("odometer:") for f in flags):
        questions.append(f"Статус одометра `{meta['odometer_status']}` — проверить фактический пробег.")
    non_running = [s.lower() for s in common_rules.get("non_running_statuses", ["Stationary", "Starts", "No information"])]
    veh_status_low = str(lot.get("status", "")).lower()
    if any(nr in veh_status_low for nr in non_running) or "key missing" in veh_status_low:
        questions.append(f"Состояние на аукционе: {lot['status']}.")
    if any(f.startswith("warn_damage:") for f in flags):
        questions.append(f"Множественные повреждения (`{lot['damage']}`).")
    if "vin_power_mismatch" in flags:
        for w in meta.get("vin_warnings") or []:
            if "Конфликт VIN" in w:
                questions.append(w)
    if "vin_year_mismatch" in flags:
        for w in meta.get("vin_warnings") or []:
            if "Конфликт года выпуска" in w:
                questions.append(w)
    if "doc_parts_only" in flags:
        questions.append(f"Документ `{lot['sale_doc']}` — `doc: parts_only`.")
    elif "check_doc" in flags:
        questions.append(f"Чистый титул (`{lot['sale_doc']}`) при страховом продавце (`flag: check_doc`).")
    elif "doc_unverified" in flags:
        questions.append(f"Документ `{lot['sale_doc']}` расшифрован неуверенно (`doc: unverified`).")
    if "secondary_unchecked" in flags:
        questions.append("Вторичное повреждение не проверено (rules/common.md, разд. 3).")
    return questions


# ---------------------------------------------------------------------------
# Subcommand helpers (`plan`, `build`, `publish`, `audit`)
# ---------------------------------------------------------------------------

def _emit_json(payload_obj: dict[str, Any], out_path: str | None = None) -> None:
    payload = json.dumps(payload_obj, ensure_ascii=False, indent=2) + "\n"
    if out_path:
        out_p = Path(out_path)
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(payload, encoding="utf-8", newline="\n")
    print(payload, end="")


def _load_and_validate_build_details(
    details_path: str | None,
    raw_lot_ids: set[str],
    raw_vins_by_lot: dict[str, str],
) -> tuple[int, dict[str, Any] | None, dict[str, dict[str, Any]], list[str]]:
    details_map: dict[str, dict[str, Any]] = {}
    details_not_found: list[str] = []
    if not details_path:
        return EXIT_OK, None, details_map, details_not_found

    det_raw = monitor_io.load_raw_details_input(Path(details_path))
    det_code, det_err, det_warnings = monitor_io.validate_raw_details(
        det_raw,
        raw_lot_ids=raw_lot_ids,
        raw_vins_by_lot=raw_vins_by_lot,
    )
    if det_code != EXIT_OK:
        status_label = {
            EXIT_BLOCKED: "blocked",
            EXIT_INCOMPLETE: "incomplete",
            EXIT_LAYOUT: "layout_error",
        }.get(det_code, "error")
        err_out = {
            "status": status_label,
            "exit_code": det_code,
            "reason": det_err,
            "layout_warnings": det_warnings,
        }
        return det_code, err_out, details_map, details_not_found

    for entry in det_raw.get("lots") or []:
        st = entry.get("status")
        lid = str(entry.get("lot_id") or "").strip()
        if st == "not_found":
            details_not_found.append(lid)
        elif st == "ok":
            details_map[lid] = entry
    return EXIT_OK, None, details_map, details_not_found


def _check_detail_completeness(
    ev: dict[str, Any],
    details_map: dict[str, dict[str, Any]],
    details_not_found: list[str],
    has_details_arg: bool,
) -> dict[str, Any] | None:
    covered_detail_ids = set(details_map.keys()) | set(details_not_found)
    missing_detail_ids = sorted({
        d["lot_id"]
        for d in ev["detail_urls"]
        if d["lot_id"] not in covered_detail_ids
    })
    incomplete_secondary_detail_ids = sorted({
        d["lot_id"]
        for d in ev["detail_urls"]
        if d["lot_id"] in details_map
        and (set(d.get("reasons") or []) & SECONDARY_DETAIL_REASONS)
    })
    incomplete_seller_detail_ids = sorted({
        d["lot_id"]
        for d in ev["detail_urls"]
        if d["lot_id"] in details_map
        and (set(d.get("reasons") or []) & SELLER_DETAIL_REASONS)
    })
    if not (missing_detail_ids or incomplete_secondary_detail_ids or incomplete_seller_detail_ids):
        return None

    reason_parts: list[str] = []
    if missing_detail_ids:
        if has_details_arg:
            reason_parts.append(
                "Файл --details не покрывает все лоты из plan.detail_urls "
                f"(пропущено {len(missing_detail_ids)}: {', '.join(missing_detail_ids)})."
            )
        else:
            reason_parts.append(
                "Не передан --details, но plan.detail_urls требует дообогащения лотов "
                f"(пропущено {len(missing_detail_ids)}: {', '.join(missing_detail_ids)}); "
                "передайте --details либо --allow-incomplete-details."
            )
    if incomplete_secondary_detail_ids:
        reason_parts.append(
            "В файле --details (status=ok) оставлена пустая ячейка secondary_damage для лотов, "
            "требующих проверки вторичных повреждений "
            f"({len(incomplete_secondary_detail_ids)}: {', '.join(incomplete_secondary_detail_ids)}); "
            "укажите None (если на странице '---' или 'None') либо фактическое значение со страницы."
        )
    if incomplete_seller_detail_ids:
        reason_parts.append(
            "В файле --details (status=ok) не подтверждён статус продавца (`seller_approved`: yes/no) "
            "для лотов, требующих проверки продавца "
            f"({len(incomplete_seller_detail_ids)}: {', '.join(incomplete_seller_detail_ids)}); "
            "укажите yes (есть голубая галочка Approved) либо no (галочки нет)."
        )
    return {
        "status": "incomplete",
        "exit_code": EXIT_INCOMPLETE,
        "reason": " ".join(reason_parts),
        "missing_detail_ids": missing_detail_ids,
        "incomplete_secondary_detail_ids": incomplete_secondary_detail_ids,
        "incomplete_seller_detail_ids": incomplete_seller_detail_ids,
    }


def _compute_excluded_cache_delta(
    details_map: dict[str, dict[str, Any]],
    passing_ids: set[str],
    excl_eval_map: dict[str, dict[str, Any]],
    excl_lots: dict[str, dict[str, Any]],
    common_rules: dict[str, Any],
    raw_observed_at: Any,
) -> dict[str, dict[str, Any]]:
    delta: dict[str, dict[str, Any]] = {}
    for lid, det in sorted(details_map.items()):
        if det.get("status") != "ok" or lid in passing_ids:
            continue
        if (
            det.get("seller") is None
            and det.get("seller_approved") is None
            and det.get("secondary_damage") is None
            and det.get("loss_type") is None
        ):
            continue
        existing = excl_lots.get(lid, {})
        ev_ex = excl_eval_map.get(lid)
        if ev_ex is not None:
            eff_sale_doc = ev_ex.get("sale_doc") or existing.get("sale_doc")
            eff_seller = ev_ex.get("seller") if ev_ex.get("seller") is not None else existing.get("seller")
            eff_approved = ev_ex.get("seller_approved") if ev_ex.get("seller_approved") is not None else existing.get("seller_approved")
            eff_seller_status = ev_ex.get("seller_status") or existing.get("seller_status")
            eff_export = ev_ex.get("export_ok") if ev_ex.get("export_ok") is not None else existing.get("export_ok")
            eff_loss = ev_ex.get("loss_type") or existing.get("loss_type")
            eff_sec = ev_ex.get("secondary_damage") if ev_ex.get("secondary_damage") is not None else existing.get("secondary_damage")
            eff_sec_chk = bool(ev_ex.get("secondary_checked") or existing.get("secondary_checked"))
        else:
            eff_sale_doc = det.get("sale_doc") or existing.get("sale_doc")
            det_doc_class = domain_rules.classify_sale_doc(eff_sale_doc, common_rules)
            det_seller_eval = evaluate_seller(det.get("seller"), det.get("seller_approved"), det_doc_class, common_rules)
            eff_seller = det.get("seller") if det.get("seller") is not None else existing.get("seller")
            eff_approved = det.get("seller_approved") if det.get("seller_approved") is not None else existing.get("seller_approved")
            eff_seller_status = det_seller_eval["seller_status"] if det.get("seller") is not None else existing.get("seller_status")
            eff_export = det.get("export_ok") if det.get("export_ok") is not None else existing.get("export_ok")
            eff_loss = det.get("loss_type") or existing.get("loss_type")
            eff_sec = det.get("secondary_damage") if det.get("secondary_damage") is not None else existing.get("secondary_damage")
            eff_sec_chk = bool(det.get("secondary_damage") is not None or existing.get("secondary_checked"))
        updated_excl = {
            "vin": (det.get("vin") or (ev_ex or {}).get("vin") or existing.get("vin") or "").upper() or None,
            "seller": eff_seller,
            "seller_approved": eff_approved,
            "seller_status": eff_seller_status,
            "sale_doc": eff_sale_doc,
            "export_ok": eff_export,
            "loss_type": eff_loss,
            "secondary_damage": eff_sec,
            "secondary_checked": eff_sec_chk,
            "checked_at": det.get("observed_at") or raw_observed_at,
        }
        if updated_excl != existing:
            delta[lid] = updated_excl
    return delta


def _compute_excluded_existing_updates(
    excl_eval_map: dict[str, dict[str, Any]],
    passing_ids: set[str],
    reg_idx: dict[str, Any],
) -> dict[str, dict[str, Any]]:
    updates: dict[str, dict[str, Any]] = {}
    known_lots_idx = reg_idx.get("lots") or {}
    facts_idx = reg_idx.get("facts") or {}
    excl_cache_lots = (reg_idx.get("excluded_cache") or {}).get("lots") or {}
    for lid, ev_ex in sorted(excl_eval_map.items()):
        if lid in passing_ids or lid not in known_lots_idx:
            continue
        reg_f = facts_idx.get(lid) or {}
        excl_entry = excl_cache_lots.get(lid) or {}
        seller_confirmed = bool(
            ev_ex.get("seller_from_detail") or excl_entry.get("seller_status") == "non_insurer"
        )
        damage_confirmed = bool(
            ev_ex.get("damage_from_detail") or excl_entry.get("secondary_checked")
        )
        needs_seller_sync = (
            seller_confirmed
            and ev_ex.get("seller_status") == "non_insurer"
            and reg_f.get("_reg_seller_status") != "non_insurer"
        )
        ex_reason = str(ev_ex.get("reason") or "")
        needs_damage_sync = bool(
            damage_confirmed
            and ev_ex.get("secondary_checked")
            and ex_reason.startswith(("damage_secondary:", "damage_loss:"))
            and (
                not reg_f.get("_reg_secondary_checked")
                or reg_f.get("_reg_secondary_damage") != ev_ex.get("secondary_damage")
            )
        )
        if needs_seller_sync or needs_damage_sync:
            upd: dict[str, Any] = {
                "vin": ev_ex.get("vin"),
                "reason": ex_reason,
                "sale_doc": ev_ex.get("sale_doc") if (ev_ex.get("from_detail") or excl_entry.get("sale_doc")) else None,
                "export_ok": ev_ex.get("export_ok") if (ev_ex.get("from_detail") or excl_entry.get("export_ok") is not None) else None,
            }
            if needs_seller_sync:
                upd["seller"] = ev_ex.get("seller")
                upd["seller_approved"] = ev_ex.get("seller_approved")
                upd["seller_status"] = ev_ex.get("seller_status")
            if needs_damage_sync:
                upd["damage"] = ev_ex.get("damage")
                upd["secondary_damage"] = ev_ex.get("secondary_damage")
                upd["secondary_checked"] = True
            updates[lid] = upd
    return updates


def _render_snapshot_csv(passing: list[dict[str, Any]], common_rules: dict[str, Any]) -> str:
    csv_columns = list(common_rules.get("csv_columns") or LEGACY_CSV_COLUMNS)
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=csv_columns, extrasaction="ignore", lineterminator="\n")
    writer.writeheader()
    for row in passing:
        writer.writerow(row)
    return buf.getvalue()


def cmd_plan(args: argparse.Namespace) -> int:
    repo_root = Path(args.repo_root).resolve()
    common_rules, search_cfg, model_rules = load_configs(repo_root, args.search)
    err_st = _check_search_runnable(search_cfg, args.allow_suspended)
    if err_st:
        print(json.dumps({"status": "error", "exit_code": EXIT_ERROR, "reason": err_st}, ensure_ascii=False, indent=2))
        return EXIT_ERROR

    raw = monitor_io.load_raw_search_input(Path(args.raw))
    code, err = monitor_io.validate_raw_search(raw)
    if code != EXIT_OK:
        out = monitor_io.format_raw_validation_error(raw, code, err)
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return code

    reg_idx = load_registry_index(repo_root)
    vpic_mode = getattr(args, "vpic_mode", "auto")
    vpic_cache_path = repo_root / "state" / "vpic_cache.json"
    existing_vpic_entries = dict((vin_validator.load_vpic_cache(vpic_cache_path).get("entries") or {}))
    ev = evaluate_lots(
        raw,
        common_rules,
        search_cfg,
        model_rules,
        reg_idx,
        vpic_mode=vpic_mode,
        vpic_cache_path=vpic_cache_path,
        vpic_refresh=bool(getattr(args, "refresh_vpic", False)),
        vpic_save_cache=False,
    )

    plan_vpic_delta: dict[str, dict[str, Any]] = {}
    if vpic_mode == "auto" and ev.get("_pending_vpic_cache") is not None:
        pending_entries = ev["_pending_vpic_cache"].get("entries") or {}
        for k, v in sorted(pending_entries.items()):
            if existing_vpic_entries.get(k) != v:
                plan_vpic_delta[k] = v

    plan = {
        "status": "ok",
        "search": args.search,
        "line": search_cfg["line"],
        "search_status": search_cfg["status"],
        "observed_at": raw.get("observed_at"),
        "source_mode": raw.get("source_mode", "json"),
        "calibrated": bool(raw.get("calibrated", False)),
        "vpic_mode": vpic_mode,
        "vpic_cache_hits": ev["vpic_cache_hits"],
        "vpic_fetched_count": ev["vpic_fetched_count"],
        "vpic_cache_delta": plan_vpic_delta,
        "total_raw": ev["total_raw"],
        "candidates_count": ev["passed_count"],
        "cached_hits": ev["cached_hits"],
        "excluded_by_reason": ev["excluded_by_reason"],
        "invalid_vin_rows": ev["invalid_vin_rows"],
        "missing_mileage_rows": ev["missing_mileage_rows"],
        "unparsed_date_rows": ev["unparsed_date_rows"],
        "detail_urls_count": len(ev["detail_urls"]),
        "detail_urls": ev["detail_urls"],
        "relisted_lots": ev["relisted_lots"],
        "unknown_vin_codes": ev["unknown_vin_codes"],
        "vin_power_mismatches": ev["vin_power_mismatches"],
        "vpic_resolutions": ev["vpic_resolutions"],
        "vpic_rule_suggestions": ev["vpic_rule_suggestions"],
        "vpic_warnings": ev["vpic_warnings"],
    }
    _emit_json(plan, args.out)
    return EXIT_OK


def cmd_build(args: argparse.Namespace) -> int:
    repo_root = Path(args.repo_root).resolve()
    common_rules, search_cfg, model_rules = load_configs(repo_root, args.search)
    err_st = _check_search_runnable(search_cfg, args.allow_suspended)
    if err_st:
        print(json.dumps({"status": "error", "exit_code": EXIT_ERROR, "reason": err_st}, ensure_ascii=False, indent=2))
        return EXIT_ERROR

    if args.timestamp:
        ts_err = monitor_io.validate_snapshot_timestamp(str(args.timestamp))
        if ts_err:
            print(json.dumps({"status": "error", "exit_code": EXIT_ERROR, "reason": ts_err}, ensure_ascii=False, indent=2))
            return EXIT_ERROR

    raw = monitor_io.load_raw_search_input(Path(args.raw))
    code, err = monitor_io.validate_raw_search(raw)
    if code != EXIT_OK:
        out = monitor_io.format_raw_validation_error(raw, code, err)
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return code

    raw_lot_ids = {
        str(x.get("lot_id") or "").strip()
        for x in (raw.get("lots") or [])
        if isinstance(x, dict) and str(x.get("lot_id") or "").strip()
    }
    raw_vins_by_lot = {
        str(x.get("lot_id") or "").strip(): str(x.get("vin") or "").strip().upper()
        for x in (raw.get("lots") or [])
        if isinstance(x, dict)
        and str(x.get("lot_id") or "").strip()
        and str(x.get("vin") or "").strip()
    }

    det_code, det_err_out, details_map, details_not_found = _load_and_validate_build_details(
        args.details, raw_lot_ids, raw_vins_by_lot
    )
    if det_code != EXIT_OK:
        print(json.dumps(det_err_out, ensure_ascii=False, indent=2))
        return det_code

    vpic_overlay: dict[str, Any] | None = None
    plan_arg = getattr(args, "plan", None)
    if plan_arg:
        plan_obj = json.loads(Path(plan_arg).read_text(encoding="utf-8"))
        if isinstance(plan_obj, dict) and isinstance(plan_obj.get("vpic_cache_delta"), dict):
            vpic_overlay = plan_obj["vpic_cache_delta"]

    reg_idx = load_registry_index(repo_root)
    vpic_mode = getattr(args, "vpic_mode", "auto")
    vpic_cache_path = repo_root / "state" / "vpic_cache.json"
    existing_vpic_entries = dict((vin_validator.load_vpic_cache(vpic_cache_path).get("entries") or {}))
    ev = evaluate_lots(
        raw,
        common_rules,
        search_cfg,
        model_rules,
        reg_idx,
        details_map=details_map,
        details_not_found_ids=set(details_not_found),
        vpic_mode=vpic_mode,
        vpic_cache_path=vpic_cache_path,
        vpic_overlay_entries=vpic_overlay,
        vpic_refresh=bool(getattr(args, "refresh_vpic", False)),
        vpic_save_cache=False,
    )

    if not getattr(args, "allow_incomplete_details", False):
        incomplete_out = _check_detail_completeness(ev, details_map, details_not_found, bool(args.details))
        if incomplete_out is not None:
            print(json.dumps(incomplete_out, ensure_ascii=False, indent=2))
            return EXIT_INCOMPLETE

    vpic_cache_delta: dict[str, dict[str, Any]] = {}
    if vpic_mode == "auto":
        merged_vpic_candidates: dict[str, Any] = {}
        if isinstance(vpic_overlay, dict):
            merged_vpic_candidates.update(vpic_overlay)
        if ev.get("_pending_vpic_cache") is not None:
            merged_vpic_candidates.update(ev["_pending_vpic_cache"].get("entries") or {})
        for k, v in sorted(merged_vpic_candidates.items()):
            if existing_vpic_entries.get(k) != v:
                vpic_cache_delta[k] = v

    excl_eval_map = ev.get("excluded_details_eval") or {}
    passing_ids = {lot["lot_id"] for lot in ev["passing"]}
    excluded_cache_delta: dict[str, dict[str, Any]] = {}
    if args.update_cache and details_map:
        excl_lots = (reg_idx.get("excluded_cache") or {}).get("lots") or {}
        excluded_cache_delta = _compute_excluded_cache_delta(
            details_map, passing_ids, excl_eval_map, excl_lots, common_rules, raw.get("observed_at")
        )
    excluded_existing_updates = _compute_excluded_existing_updates(excl_eval_map, passing_ids, reg_idx)

    search_id = str(search_cfg.get("id") or args.search)
    line = str(search_cfg["line"])
    prev_path = latest_snapshot_path(repo_root, search_id)
    prev_rows = load_snapshot_csv(prev_path) if prev_path else []
    diff = compute_snapshot_diff(prev_rows, ev["passing"])

    ts_str = args.timestamp
    if not ts_str:
        obs = raw.get("observed_at")
        if obs:
            dt = datetime.fromisoformat(str(obs).strip().replace("Z", "+00:00"))
            dt = dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)
        else:
            dt = datetime.now(timezone.utc)
        ts_str = dt.strftime("%Y-%m-%dT%H%MZ")

    snap_rel = f"snapshots/{search_id}/{ts_str}.csv"
    csv_text = _render_snapshot_csv(ev["passing"], common_rules)

    snapshot_skipped_unchanged = False
    if args.write_snapshot and args.skip_unchanged and prev_path is not None:
        prev_text = prev_path.read_text(encoding="utf-8").replace("\r\n", "\n")
        if prev_text == csv_text:
            snapshot_skipped_unchanged = True

    new_lots = [lot for lot in ev["passing"] if lot["_meta"]["is_new_lot"]]
    report = {
        "schema_version": 2,
        "status": "ok",
        "search": search_id,
        "line": line,
        "search_status": search_cfg["status"],
        "observed_at": raw.get("observed_at") or reg.utc_now_iso(),
        "timestamp": ts_str,
        "write_snapshot": bool(args.write_snapshot),
        "skip_unchanged": bool(args.skip_unchanged),
        "update_cache": bool(args.update_cache),
        "snapshot_path": snap_rel,
        "snapshot_csv_text": csv_text,
        "snapshot_written": False,
        "snapshot_skipped_unchanged": snapshot_skipped_unchanged,
        "previous_snapshot": prev_path.relative_to(repo_root).as_posix() if prev_path else None,
        "cache_updated": False,
        "excluded_cache_delta": excluded_cache_delta,
        "excluded_existing_updates": excluded_existing_updates,
        "vpic_cache_delta": vpic_cache_delta,
        "total_raw": ev["total_raw"],
        "passed_count": ev["passed_count"],
        "excluded_by_reason": ev["excluded_by_reason"],
        "excluded_by_lot": ev["excluded_by_lot"],
        "invalid_vin_rows": ev["invalid_vin_rows"],
        "missing_mileage_rows": ev["missing_mileage_rows"],
        "unparsed_date_rows": ev["unparsed_date_rows"],
        "cached_hits": ev["cached_hits"],
        "details_not_found": sorted(set(details_not_found)),
        "unverified_sellers": ev["unverified_sellers"],
        "unknown_vin_codes": ev["unknown_vin_codes"],
        "vin_power_mismatches": ev["vin_power_mismatches"],
        "vpic_mode": vpic_mode,
        "vpic_cache_hits": ev["vpic_cache_hits"],
        "vpic_fetched_count": ev["vpic_fetched_count"],
        "vpic_resolutions": ev["vpic_resolutions"],
        "vpic_rule_suggestions": ev["vpic_rule_suggestions"],
        "vpic_warnings": ev["vpic_warnings"],
        "relisted_lots": ev["relisted_lots"],
        "diff": diff,
        "raw_lot_ids": ev["raw_lot_ids"],
        "new_lots_count": len(new_lots),
        "new_lots": new_lots,
        "passing": ev["passing"],
    }
    _emit_json(report, args.out)
    return EXIT_OK


# ---------------------------------------------------------------------------
# `publish` two-phase helpers
# ---------------------------------------------------------------------------

def _plan_snapshot_write(
    repo_root: Path,
    report: dict[str, Any],
    search_id: str,
    snap_rel: str,
    ts_str: str,
    dry_run: bool,
    planned_writes: dict[Path, str],
) -> tuple[str, str | None, bool, bool, str | None]:
    snapshot_written = False
    snapshot_skipped_unchanged = False
    csv_text = report.get("snapshot_csv_text")
    effective_snap_rel: str | None = snap_rel or None

    if report.get("write_snapshot") and isinstance(csv_text, str):
        prev_path = latest_snapshot_path(repo_root, search_id)
        if report.get("skip_unchanged") and prev_path is not None:
            prev_text = prev_path.read_text(encoding="utf-8").replace("\r\n", "\n")
            if prev_text == csv_text:
                snapshot_skipped_unchanged = True
                snap_rel = prev_path.relative_to(repo_root).as_posix()
                effective_snap_rel = snap_rel
        if not snapshot_skipped_unchanged:
            if not snap_rel:
                snap_rel = f"snapshots/{search_id}/{ts_str}.csv"
            snap_path, snap_err = monitor_io.validate_snapshot_rel_path(repo_root, snap_rel, search_id)
            if snap_err or snap_path is None:
                return snap_rel, effective_snap_rel, False, False, snap_err
            effective_snap_rel = snap_rel
            old_snap = snap_path.read_text(encoding="utf-8") if snap_path.exists() else None
            if old_snap != csv_text and not dry_run:
                planned_writes[snap_path] = csv_text
                snapshot_written = True
    else:
        if effective_snap_rel and not (repo_root / effective_snap_rel).is_file():
            effective_snap_rel = None

    return snap_rel, effective_snap_rel, snapshot_written, snapshot_skipped_unchanged, None


def _plan_state_cache_writes(
    repo_root: Path,
    report: dict[str, Any],
    search_id: str,
    line: str,
    observed_at: str,
    effective_snap_rel: str | None,
    total_raw: int,
    passed_count: int,
    dry_run: bool,
    planned_writes: dict[Path, str],
) -> tuple[bool, bool, bool]:
    # 1) `state/excluded_lots.json` (monotonic `checked_at`)
    excluded_cache_updated = False
    excl_delta = report.get("excluded_cache_delta")
    if isinstance(excl_delta, dict) and excl_delta and report.get("update_cache", True):
        excl_path = repo_root / "state" / "excluded_lots.json"
        excl_cache = load_excluded_lots_cache(excl_path)
        excl_lots = copy.deepcopy(excl_cache.get("lots") or {})
        changed_excl = False
        for lid_k, entry_v in sorted(excl_delta.items()):
            if not isinstance(entry_v, dict):
                continue
            prev_e = excl_lots.get(lid_k)
            if isinstance(prev_e, dict):
                prev_ts = prev_e.get("checked_at")
                inc_ts = entry_v.get("checked_at")
                if prev_ts and inc_ts and _pick_newer_iso(str(prev_ts), str(inc_ts)) == str(prev_ts) and str(prev_ts) != str(inc_ts):
                    continue
            if prev_e != entry_v:
                excl_lots[lid_k] = entry_v
                changed_excl = True
        if changed_excl and not dry_run:
            excl_cache["lots"] = excl_lots
            planned_writes[excl_path] = format_excluded_lots_cache(excl_cache)
            excluded_cache_updated = True

    # 2) `state/vpic_cache.json` (pruning expired entries)
    vpic_cache_updated = False
    vpic_delta = report.get("vpic_cache_delta")
    if isinstance(vpic_delta, dict) and vpic_delta:
        vpic_path = repo_root / "state" / "vpic_cache.json"
        vpic_cache = vin_validator.load_vpic_cache(vpic_path)
        now_dt = datetime.now(timezone.utc)
        orig_entries = dict(vpic_cache.get("entries") or {})
        merged_entries = {
            k: v
            for k, v in orig_entries.items()
            if vin_validator._is_entry_fresh(v, now=now_dt)
        }
        for key_k, entry_v in sorted(vpic_delta.items()):
            if isinstance(entry_v, dict) and vin_validator._is_entry_fresh(entry_v, now=now_dt):
                merged_entries[key_k] = entry_v
        if merged_entries != orig_entries and not dry_run:
            ordered_vpic = {
                "schema_version": int(vpic_cache.get("schema_version", 1)),
                "updated_at": reg.utc_now_iso(),
                "entries": dict(sorted(merged_entries.items())),
            }
            planned_writes[vpic_path] = json.dumps(ordered_vpic, ensure_ascii=False, indent=2) + "\n"
            vpic_cache_updated = True

    # 3) `state/monitor_runs.json` (advances even on 0-lot runs / skip_unchanged)
    monitor_runs_updated = False
    runs_path = repo_root / "state" / "monitor_runs.json"
    runs_cache = load_monitor_runs_cache(runs_path)
    orig_runs = copy.deepcopy(runs_cache.get("runs") or {})
    new_runs = copy.deepcopy(orig_runs)
    prev_run = new_runs.get(search_id) if isinstance(new_runs.get(search_id), dict) else None
    should_update_run = True
    if prev_run and prev_run.get("last_observed_at"):
        prev_obs = str(prev_run["last_observed_at"])
        if _pick_newer_iso(prev_obs, observed_at) == prev_obs and prev_obs != observed_at:
            should_update_run = False
    if should_update_run:
        run_snap_ref = effective_snap_rel or (prev_run.get("snapshot_path") if prev_run else None)
        new_runs[search_id] = {
            "line": line,
            "last_observed_at": observed_at,
            "total_raw": int(total_raw),
            "passed_count": int(passed_count),
            "snapshot_path": run_snap_ref,
        }
    if new_runs != orig_runs and not dry_run:
        runs_cache["runs"] = new_runs
        planned_writes[runs_path] = format_monitor_runs_cache(runs_cache)
        monitor_runs_updated = True

    return excluded_cache_updated, vpic_cache_updated, monitor_runs_updated


def _upsert_passing_lots(
    passing_list: list[dict[str, Any]],
    vehicles: dict[str, dict[str, Any]],
    lots: dict[str, dict[str, Any]],
    lots_by_vin: dict[str, list[dict[str, Any]]],
    *,
    line: str,
    observed_at: str,
    effective_snap_rel: str | None,
    common_rules: dict[str, Any],
    search_cfg: dict[str, Any],
    model_rules: dict[str, Any],
) -> tuple[list[str], set[str], list[str], list[str]]:
    seller_missing_vals, seller_likely_names, seller_generic_names = _seller_name_sets(common_rules)
    non_named_sellers = seller_missing_vals | seller_likely_names | seller_generic_names

    vehicles_created: list[str] = []
    vehicles_updated: set[str] = set()
    lots_created: list[str] = []
    lots_updated: list[str] = []

    for item in passing_list:
        lid = str(item["lot_id"])
        vin = str(item["vin"]).upper()
        meta = item.get("_meta") or {}
        decode_src = meta.get("decode_source")
        prov_source = reg.decode_source_to_provenance(decode_src, meta.get("decode_confidence"))

        vdata = vehicles.get(vin)
        if vdata is None:
            vdata = reg.create_vehicle(
                vin=vin,
                line=line,
                make=model_rules.get("make"),
                model=model_rules.get("model"),
                year=int(item["year"]) if item.get("year") not in ("", None) else None,
                trim=meta.get("canonical_trim") or "unknown",
                engine=meta.get("canonical_engine"),
                body=meta.get("body"),
                drive=meta.get("drive"),
                observed_at=observed_at,
                source=prov_source,
                actor="monitor",
                lot_id=lid,
            )
            vehicles[vin] = vdata
            vehicles_created.append(vin)
        else:
            existing_vline = str(vdata.get("line") or "")
            if existing_vline and existing_vline != line:
                raise ValueError(
                    f"Cross-line VIN conflict: VIN `{vin}` belongs to line `{existing_vline}`, "
                    f"cannot publish lot `{lid}` in line `{line}`."
                )
            if decode_src != "vehicle_passport":
                v_facts: dict[str, Any] = {}
                if meta.get("canonical_trim") and meta["canonical_trim"] != "unknown":
                    v_facts["trim"] = meta["canonical_trim"]
                if meta.get("canonical_engine"):
                    v_facts["engine"] = meta["canonical_engine"]
                if meta.get("body"):
                    v_facts["body"] = meta["body"]
                if meta.get("drive"):
                    v_facts["drive"] = meta["drive"]
                v_src = prov_source
            else:
                v_facts = {}
                cand_eng = meta.get("raw_canonical_engine") or meta.get("canonical_engine")
                cand_body = meta.get("raw_body") or meta.get("body")
                cand_drive = meta.get("raw_drive") or meta.get("drive")
                if cand_eng:
                    v_facts["engine"] = cand_eng
                if cand_body:
                    v_facts["body"] = cand_body
                if cand_drive:
                    v_facts["drive"] = cand_drive
                v_src = reg.decode_source_to_provenance(
                    meta.get("raw_decode_source") or "rules",
                    meta.get("raw_decode_confidence") or "unknown",
                )
            if v_facts:
                vres = reg.apply_vehicle_facts(
                    vdata,
                    facts=v_facts,
                    source=v_src,
                    actor="monitor",
                    observed_at=observed_at,
                    model_rules=model_rules,
                    search_cfg=search_cfg,
                    lot_id=lid,
                )
                if vres["changed"]:
                    vehicles_updated.add(vin)

        incoming_state = _map_sale_status_to_auction_state(item.get("sale_status"))
        exp_bool = True if item.get("export_ok") == "yes" else (False if item.get("export_ok") == "no" else None)
        est_min = int(item["est_min_usd"]) if item.get("est_min_usd") not in ("", None) else None
        est_max = int(item["est_max_usd"]) if item.get("est_max_usd") not in ("", None) else None
        buy_now = int(item["buy_now_usd"]) if item.get("buy_now_usd") not in ("", None) else None
        cur_bid = int(item["current_bid_usd"]) if item.get("current_bid_usd") not in ("", None) else None
        bid_explicit = bool(meta.get("current_bid_explicit", item.get("current_bid_usd") not in ("", None)))
        new_listing = {
            "mileage_k": int(item["mileage_k"]) if item.get("mileage_k") not in ("", None) else None,
            "mileage_conf": int(item["mileage_conf"]) if item.get("mileage_conf") not in ("", None) else None,
            "odometer_status": meta.get("odometer_status"),
            "seller": item.get("seller"),
            "seller_approved": meta.get("seller_approved"),
            "seller_status": item.get("seller_status"),
            "sale_doc": item.get("sale_doc"),
            "export_ok": exp_bool,
            "location": item.get("location"),
            "damage": item.get("damage"),
            "secondary_damage": item.get("secondary_damage") or None,
            "secondary_checked": bool(meta.get("secondary_checked", False)),
            "vehicle_status": item.get("status"),
            "airbags": meta.get("airbags"),
            "keys": meta.get("keys"),
            "est_min_usd": est_min,
            "est_max_usd": est_max,
            "auction_start_gmt": item.get("auction_start_gmt") or None,
            "current_bid_usd": cur_bid,
            "buy_now_usd": buy_now,
            "open_questions": _build_listing_open_questions(item, common_rules),
        }

        existing_lot = lots.get(lid)
        if existing_lot is None:
            ldata: dict[str, Any] = {
                "schema_version": reg.SCHEMA_VERSION,
                "entity": "lot",
                "lot_id": lid,
                "vin": vin,
                "line": line,
                "platform": item.get("auction") or ("IAAI" if lid.startswith("0-") else "Copart"),
                "url": item.get("url"),
                "first_seen_at": observed_at,
                "last_seen_at": observed_at,
                "first_snapshot": effective_snap_rel,
                "auction_state": incoming_state or "upcoming",
                "decision": "new",
                "decision_reason": None,
                "decision_at": None,
                "v_limit_usd": None,
                "counteroffer_usd": None,
                "listing": new_listing,
                "media": None,
                "history": None,
                "repair": None,
                "value": None,
            }
            lots[lid] = ldata
            lots_by_vin[vin].append(ldata)
            lots_created.append(lid)
        else:
            ldata = existing_lot
            if _is_older_iso(observed_at, ldata.get("last_seen_at")):
                continue
            ldata["last_seen_at"] = _pick_newer_iso(ldata.get("last_seen_at"), observed_at)
            if item.get("url"):
                ldata["url"] = item["url"]
            old_lst = ldata.get("listing") or {}
            old_state = ldata.get("auction_state")
            state_res = reg.apply_public_auction_state(
                ldata,
                incoming_state,
                observed_at=observed_at,
                incoming_event_gmt=new_listing.get("auction_start_gmt"),
            )
            has_prev_listing_event = reg.parse_gmt_datetime(old_lst.get("auction_start_gmt")) is not None
            old_st_norm = str(old_state or "").strip().lower()
            is_new_round = bool(
                state_res["has_new_future_round"]
                and (has_prev_listing_event or old_st_norm in ("not_sold", "pending_result", "counteroffer", "refused"))
            )
            if not bid_explicit:
                new_listing["current_bid_usd"] = None if is_new_round else old_lst.get("current_bid_usd")
            for keep_k in ("airbags", "keys", "odometer_status", "secondary_damage", "est_min_usd", "est_max_usd"):
                if new_listing.get(keep_k) is None and old_lst.get(keep_k) is not None:
                    new_listing[keep_k] = old_lst[keep_k]
            if old_lst.get("secondary_checked"):
                new_listing["secondary_checked"] = True
            best_loc = _choose_best_location(None, new_listing.get("location"), old_lst.get("location"))
            if best_loc:
                new_listing["location"] = best_loc
            old_sel = str(old_lst.get("seller") or "").strip()
            new_sel = str(new_listing.get("seller") or "").strip()
            if (
                old_lst.get("seller_status") == "insurer"
                and old_sel
                and old_sel.lower() not in non_named_sellers
                and new_sel.lower() in non_named_sellers
                and new_listing.get("seller_status") != "non_insurer"
            ):
                new_listing["seller"] = old_sel
                new_listing["seller_approved"] = old_lst.get("seller_approved")
                new_listing["seller_status"] = "insurer"
            ldata["listing"] = new_listing
            lots_updated.append(lid)

    return vehicles_created, vehicles_updated, lots_created, lots_updated


def _apply_excluded_existing_sync(
    excl_existing_map: Any,
    touched_passing: set[str],
    lots: dict[str, dict[str, Any]],
    *,
    observed_at: str | None = None,
) -> list[str]:
    lots_excluded_synced: list[str] = []
    if not isinstance(excl_existing_map, dict):
        return lots_excluded_synced
    for elid, eupd in sorted(excl_existing_map.items()):
        if elid in touched_passing or elid not in lots or not isinstance(eupd, dict):
            continue
        elot = lots[elid]
        if _is_older_iso(observed_at, elot.get("last_seen_at")):
            continue
        elst = elot.setdefault("listing", {})
        changed_el = False
        if eupd.get("seller_status") == "non_insurer" and elst.get("seller_status") != "non_insurer":
            if eupd.get("seller") is not None:
                elst["seller"] = eupd["seller"]
            if eupd.get("seller_approved") is not None:
                elst["seller_approved"] = eupd["seller_approved"]
            elst["seller_status"] = "non_insurer"
            changed_el = True
        if eupd.get("sale_doc") and not elst.get("sale_doc"):
            elst["sale_doc"] = eupd["sale_doc"]
            changed_el = True
        if eupd.get("export_ok") is not None and elst.get("export_ok") is None:
            elst["export_ok"] = eupd["export_ok"]
            changed_el = True
        if eupd.get("secondary_checked"):
            if eupd.get("secondary_damage") is not None and elst.get("secondary_damage") != eupd.get("secondary_damage"):
                elst["secondary_damage"] = eupd["secondary_damage"]
                changed_el = True
            if not elst.get("secondary_checked"):
                elst["secondary_checked"] = True
                changed_el = True
        if changed_el:
            old_oqs = list(elst.get("open_questions") or [])
            elst["open_questions"] = [
                q
                for q in old_oqs
                if not (elst.get("seller_status") == "non_insurer" and "seller_status: unverified" in q)
                and not (elst.get("secondary_checked") and "Вторичное повреждение не проверено" in q)
            ]
            lots_excluded_synced.append(elid)
    return lots_excluded_synced


def _build_not_seen_in_listing(
    report: dict[str, Any],
    lots: dict[str, dict[str, Any]],
    vehicles: dict[str, dict[str, Any]],
) -> list[dict[str, Any]]:
    raw_seen_ids = set(report.get("raw_lot_ids") or [])
    excluded_by_lot_map = report.get("excluded_by_lot") if isinstance(report.get("excluded_by_lot"), dict) else {}
    details_not_found_set = {str(x).strip() for x in (report.get("details_not_found") or []) if str(x).strip()}
    not_seen_in_listing: list[dict[str, Any]] = []
    handled_not_seen_ids: set[str] = set()

    for disp in (report.get("diff") or {}).get("disappeared_lots") or []:
        dlid = str(disp.get("lot_id") or "").strip()
        if dlid:
            handled_not_seen_ids.add(dlid)
        absent_from_raw = dlid not in raw_seen_ids
        detail_not_found = dlid in details_not_found_set
        excl_reason_note = None if (absent_from_raw or detail_not_found) else excluded_by_lot_map.get(dlid)
        dlot = lots.get(dlid)
        not_seen_in_listing.append({
            "lot_id": dlid,
            "vin": str(dlot.get("vin") or disp.get("vin") or "") if dlot is not None else (disp.get("vin") or ""),
            "trim": disp.get("trim") or "",
            "decision": (dlot.get("decision") or "new") if dlot is not None else None,
            "auction_state": dlot.get("auction_state") if dlot is not None else None,
            "absent_from_raw": absent_from_raw,
            "detail_not_found": detail_not_found,
            "excluded_reason": excl_reason_note,
            "last_auction_start_gmt": disp.get("last_auction_start_gmt") or "",
            "last_bid_usd": disp.get("last_bid_usd") or "",
        })

    for dlid in sorted(details_not_found_set - handled_not_seen_ids):
        dlot = lots.get(dlid)
        if dlot is None:
            continue
        dvin = str(dlot.get("vin") or "")
        dveh = (vehicles.get(dvin.upper()) or {}).get("vehicle") or {}
        dlst = dlot.get("listing") or {}
        last_bid = dlst.get("current_bid_usd")
        not_seen_in_listing.append({
            "lot_id": dlid,
            "vin": dvin,
            "trim": reg.trim_display(dveh) if dveh else "",
            "decision": dlot.get("decision") or "new",
            "auction_state": dlot.get("auction_state"),
            "absent_from_raw": dlid not in raw_seen_ids,
            "detail_not_found": True,
            "excluded_reason": None,
            "last_auction_start_gmt": str(dlst.get("auction_start_gmt") or ""),
            "last_bid_usd": "" if last_bid is None else str(last_bid),
        })

    dec_order = {"bidding": 0, "watching": 1, "new": 2, "rejected": 3}
    not_seen_in_listing.sort(
        key=lambda x: (
            dec_order.get(str(x.get("decision")), 4),
            not (x["absent_from_raw"] or x.get("detail_not_found", False)),
            x["lot_id"],
        )
    )
    return not_seen_in_listing


def _plan_registry_card_writes(
    repo_root: Path,
    vehicles: dict[str, dict[str, Any]],
    lots: dict[str, dict[str, Any]],
    lots_by_vin: dict[str, list[dict[str, Any]]],
    vehicles_created: list[str],
    vehicles_updated: set[str],
    lots_created: list[str],
    touched_lids: set[str],
    planned_writes: dict[Path, str],
) -> None:
    vehicles_created_set = set(vehicles_created)
    relisted_existing_vins: set[str] = {
        str(lots[lid]["vin"]).upper()
        for lid in lots_created
        if str(lots[lid]["vin"]).upper() not in vehicles_created_set
        and len(lots_by_vin.get(str(lots[lid]["vin"]).upper(), [])) > 1
    }
    vins_to_rerender = vehicles_updated | relisted_existing_vins
    renderer = reg.CardRenderer(repo_root)

    for vin, vdata in vehicles.items():
        if vin in vehicles_created_set or vin in vehicles_updated or any(l["lot_id"] in touched_lids for l in lots_by_vin.get(vin, [])):
            vpath = reg.vehicle_card_path(repo_root, str(vdata["line"]), str(vdata["vin"]))
            old_v = vpath.read_text(encoding="utf-8") if vpath.exists() else None
            new_v = renderer.render_vehicle(vdata, lots_by_vin.get(vin, []), notes=vdata.get("_notes"))
            if new_v != old_v:
                planned_writes[vpath] = new_v

    lids_to_render = set(touched_lids)
    for vin in sorted(vins_to_rerender):
        for sib in lots_by_vin.get(vin, []):
            lids_to_render.add(str(sib["lot_id"]))

    for lid in sorted(lids_to_render):
        ldata = lots[lid]
        lpath = reg.lot_card_path(repo_root, str(ldata["line"]), str(ldata["lot_id"]))
        old_l = lpath.read_text(encoding="utf-8") if lpath.exists() else None
        new_l = renderer.render_lot(
            ldata,
            vehicles.get(ldata["vin"]),
            sibling_lots=lots_by_vin.get(ldata["vin"], []),
            notes=ldata.get("_notes"),
        )
        if new_l != old_l:
            planned_writes[lpath] = new_l


def _build_new_lots_summary(
    lots_created: list[str],
    lots: dict[str, dict[str, Any]],
    vehicles: dict[str, dict[str, Any]],
    passing_list: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    passing_by_id = {str(item["lot_id"]): item for item in passing_list}
    summary: list[dict[str, Any]] = []
    for lid in sorted(lots_created):
        ldata = lots.get(lid)
        if ldata is None:
            continue
        vin = str(ldata["vin"])
        veh = (vehicles.get(vin) or {}).get("vehicle") or {}
        lst = ldata.get("listing") or {}
        item_rec = passing_by_id.get(lid) or {}
        trim_val = str(item_rec.get("trim") or "").strip() or reg.trim_display(veh)
        summary.append({
            "lot_id": lid,
            "vin": vin,
            "year": veh.get("year"),
            "trim": trim_val,
            "mileage_k": lst.get("mileage_k"),
            "damage": lst.get("damage"),
            "current_bid_usd": lst.get("current_bid_usd"),
            "buy_now_usd": lst.get("buy_now_usd"),
            "auction_start_gmt": lst.get("auction_start_gmt"),
            "url": ldata.get("url"),
        })
    return summary


def _commit_planned_writes(planned_writes: dict[Path, str], repo_root: Path) -> set[str]:
    """Atomically write all planned files, rolling back every modified/created file on any error."""
    applied: list[tuple[Path, bool, bytes | None]] = []
    created_dirs: list[Path] = []
    modified_files: set[str] = set()
    try:
        for target_path, content in sorted(planned_writes.items(), key=lambda kv: kv[0].as_posix()):
            missing_parents: list[Path] = []
            cur = target_path.parent
            while not cur.exists():
                missing_parents.append(cur)
                if cur == cur.parent:
                    break
                cur = cur.parent
            if missing_parents:
                target_path.parent.mkdir(parents=True, exist_ok=True)
                created_dirs.extend(reversed(missing_parents))

            existed = target_path.exists()
            old_bytes = target_path.read_bytes() if existed else None
            applied.append((target_path, existed, old_bytes))
            target_path.write_text(content, encoding="utf-8", newline="\n")
            modified_files.add(target_path.relative_to(repo_root).as_posix())
    except BaseException:
        for r_path, existed, old_bytes in reversed(applied):
            try:
                if existed and old_bytes is not None:
                    with open(r_path, "wb") as rf:
                        rf.write(old_bytes)
                elif not existed and r_path.exists():
                    r_path.unlink()
            except OSError:
                pass
        for d_path in reversed(created_dirs):
            try:
                d_path.rmdir()
            except OSError:
                pass
        raise
    return modified_files


def cmd_publish(args: argparse.Namespace) -> int:
    repo_root = Path(args.repo_root).resolve()
    report = json.loads(Path(args.report).read_text(encoding="utf-8"))
    rep_err = monitor_io.validate_build_report(report)
    if rep_err:
        print(f"[error] {rep_err}", file=sys.stderr)
        return EXIT_ERROR

    search_id = str(report["search"])
    common_rules, search_cfg, model_rules = load_configs(repo_root, search_id)
    err_st = _check_search_runnable(search_cfg, args.allow_suspended)
    if err_st:
        print(json.dumps({"status": "error", "exit_code": EXIT_ERROR, "reason": err_st}, ensure_ascii=False, indent=2))
        return EXIT_ERROR

    line = str(report.get("line") or search_cfg["line"])
    observed_at = str(report.get("observed_at") or reg.utc_now_iso())
    snap_rel = str(report.get("snapshot_path") or "")
    ts_str = str(report.get("timestamp") or "")
    ts_human = re.sub(r"T(\d{2})(\d{2})Z$", r"T\1:\2Z", ts_str)

    if snap_rel:
        _, snap_err = monitor_io.validate_snapshot_rel_path(repo_root, snap_rel, search_id)
        if snap_err:
            print(f"[error] {snap_err}", file=sys.stderr)
            return EXIT_ERROR

    # Phase 1: Pure in-memory validation, mutation on working copies & pre-rendering (zero disk writes)
    planned_writes: dict[Path, str] = {}
    snap_rel, effective_snap_rel, snapshot_written, snapshot_skipped_unchanged, snap_err = _plan_snapshot_write(
        repo_root, report, search_id, snap_rel, ts_str, bool(args.dry_run), planned_writes
    )
    if snap_err:
        print(f"[error] {snap_err}", file=sys.stderr)
        return EXIT_ERROR

    passing_list = report.get("passing") or report.get("new_lots") or []
    passed_count = int(report.get("passed_count", len(passing_list)))
    total_raw = int(report.get("total_raw", len(report.get("raw_lot_ids") or passing_list)))

    excluded_cache_updated, vpic_cache_updated, monitor_runs_updated = _plan_state_cache_writes(
        repo_root, report, search_id, line, observed_at, effective_snap_rel,
        total_raw, passed_count, bool(args.dry_run), planned_writes,
    )

    vehicles = {k: copy.deepcopy(v) for k, v in reg.load_all_vehicles(repo_root).items()}
    lots = {k: copy.deepcopy(v) for k, v in reg.load_all_lots(repo_root).items()}
    lots_by_vin: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for lobj in lots.values():
        lots_by_vin[str(lobj["vin"]).upper()].append(lobj)

    vehicles_created, vehicles_updated, lots_created, lots_updated = _upsert_passing_lots(
        passing_list, vehicles, lots, lots_by_vin,
        line=line, observed_at=observed_at, effective_snap_rel=effective_snap_rel,
        common_rules=common_rules, search_cfg=search_cfg, model_rules=model_rules,
    )
    lots_excluded_synced = _apply_excluded_existing_sync(
        report.get("excluded_existing_updates"),
        set(lots_created) | set(lots_updated),
        lots,
        observed_at=observed_at,
    )
    not_seen_in_listing = _build_not_seen_in_listing(report, lots, vehicles)

    touched_lids = set(lots_created) | set(lots_updated) | set(lots_excluded_synced)
    if not args.dry_run:
        _plan_registry_card_writes(
            repo_root, vehicles, lots, lots_by_vin,
            vehicles_created, vehicles_updated, lots_created, touched_lids, planned_writes,
        )

    # Phase 2: Commit validated writes to disk (with full rollback on any error)
    modified_files: set[str] = set()
    if not args.dry_run:
        modified_files = _commit_planned_writes(planned_writes, repo_root)

    new_lots_summary = _build_new_lots_summary(lots_created, lots, vehicles, passing_list)
    funnel_parts = ", ".join(f"{k}={v}" for k, v in (report.get("excluded_by_reason") or {}).items()) or "none"
    subject = f"Snapshot {search_id} {ts_human}: {passed_count} lots"
    body = (
        f"All: {total_raw} -> passed: {passed_count}\n"
        f"Excluded: {funnel_parts}\n"
        f"New lots: {len(lots_created)}, Relists: {len(report.get('relisted_lots') or [])}, "
        f"Changed: {len((report.get('diff') or {}).get('changed_lots') or [])}"
    )

    results: dict[str, Any] = {
        "search": search_id,
        "line": line,
        "dry_run": bool(args.dry_run),
        "snapshot_path": snap_rel,
        "snapshot_written": snapshot_written,
        "snapshot_skipped_unchanged": snapshot_skipped_unchanged,
        "excluded_cache_updated": excluded_cache_updated,
        "vpic_cache_updated": vpic_cache_updated,
        "monitor_runs_updated": monitor_runs_updated,
        "vehicles_created": sorted(vehicles_created),
        "lots_created": sorted(lots_created),
        "lots_updated_count": len(lots_updated),
        "lots_excluded_synced": sorted(lots_excluded_synced),
        "new_lots_summary": new_lots_summary,
        "not_seen_in_listing": not_seen_in_listing,
        "modified_files": sorted(modified_files),
        "commit_subject": subject,
        "commit_body": body,
    }
    _emit_json(results, getattr(args, "out", None))
    return EXIT_OK


# ---------------------------------------------------------------------------
# `audit` helpers
# ---------------------------------------------------------------------------

def _audit_common_rules(repo_root: Path, errors: list[str]) -> dict[str, Any]:
    common_path = repo_root / "rules" / "common.yaml"
    if not common_path.exists():
        errors.append("Missing rules/common.yaml")
        return {}
    common_rules = mini_yaml.load_yaml_file(common_path)
    doc_rules = common_rules.get("sale_documents") or {}
    if not isinstance(doc_rules, dict):
        errors.append("rules/common.yaml: sale_documents must be a mapping")
        return common_rules
    for pat_group in ("parts_only_patterns", "clean_patterns", "salvage_patterns"):
        pats = doc_rules.get(pat_group)
        if pats is None:
            continue
        if not isinstance(pats, list):
            errors.append(f"rules/common.yaml: sale_documents.{pat_group} must be a list")
            continue
        for idx, pat in enumerate(pats):
            if not isinstance(pat, str) or not pat:
                errors.append(f"rules/common.yaml: sale_documents.{pat_group}[{idx}] must be a non-empty string")
                continue
            try:
                re.compile(pat)
            except re.error as exc:
                errors.append(
                    f"rules/common.yaml: invalid regex in sale_documents.{pat_group}[{idx}] `{pat}`: {exc}"
                )
    return common_rules


def _audit_model_rules_file(mpath: Path, mcfg: dict[str, Any], repo_root: Path, errors: list[str]) -> None:
    allowed_confidences = {"high", "medium", "low", "unknown"}
    mrel = mpath.relative_to(repo_root).as_posix() if mpath.is_relative_to(repo_root) else str(mpath)
    vpos = mcfg.get("vin_positions")
    if not isinstance(vpos, list) or not vpos or any(
        isinstance(p, bool) or not isinstance(p, int) or not (1 <= p <= 17)
        for p in vpos
    ):
        errors.append(f"{mrel}: `vin_positions` must be a non-empty list of integers in 1..17")
        vpos_len = None
    else:
        vpos_len = len(vpos)

    vmap = mcfg.get("vin_map")
    if not isinstance(vmap, dict) or not vmap:
        errors.append(f"{mrel}: `vin_map` must be a non-empty mapping")
    else:
        for code_k, entry in vmap.items():
            code_s = str(code_k)
            if vpos_len is not None and len(code_s) != vpos_len:
                errors.append(
                    f"{mrel}: vin_map key `{code_s}` length ({len(code_s)}) != len(vin_positions) ({vpos_len})"
                )
            if not isinstance(entry, dict):
                errors.append(f"{mrel}: vin_map[`{code_s}`] must be a mapping")
                continue
            conf = entry.get("confidence")
            if str(conf) not in allowed_confidences:
                errors.append(
                    f"{mrel}: vin_map[`{code_s}`].confidence `{conf}` not in {sorted(allowed_confidences)}"
                )
            yovr = entry.get("year_overrides")
            if yovr is not None:
                if not isinstance(yovr, dict):
                    errors.append(f"{mrel}: vin_map[`{code_s}`].year_overrides must be a mapping")
                else:
                    for yr_k, ovr_v in yovr.items():
                        try:
                            yr_i = int(str(yr_k).strip())
                            if not (2000 <= yr_i <= 2035):
                                raise ValueError("out of range")
                        except ValueError:
                            errors.append(f"{mrel}: vin_map[`{code_s}`].year_overrides has invalid year key `{yr_k}`")
                            continue
                        if not isinstance(ovr_v, dict):
                            errors.append(f"{mrel}: vin_map[`{code_s}`].year_overrides[`{yr_k}`] must be a mapping")
                            continue
                        if "confidence" in ovr_v and str(ovr_v["confidence"]) not in allowed_confidences:
                            errors.append(
                                f"{mrel}: vin_map[`{code_s}`].year_overrides[`{yr_k}`].confidence `{ovr_v['confidence']}` not in {sorted(allowed_confidences)}"
                            )

    vpic_cfg = mcfg.get("vpic")
    if vpic_cfg is not None:
        if not isinstance(vpic_cfg, dict):
            errors.append(f"{mrel}: `vpic` must be a mapping")
        else:
            emk = vpic_cfg.get("expected_make")
            if emk is not None and (not isinstance(emk, str) or not emk.strip()):
                errors.append(f"{mrel}: `vpic.expected_make` must be a non-empty string")
            emods = vpic_cfg.get("expected_models")
            if emods is not None and (
                not isinstance(emods, list) or not emods or any(not isinstance(m, str) or not m.strip() for m in emods)
            ):
                errors.append(f"{mrel}: `vpic.expected_models` must be a non-empty list of strings")
            ktrims = vpic_cfg.get("known_trims")
            if ktrims is not None and (
                not isinstance(ktrims, list) or not ktrims or any(not isinstance(t, str) or not t.strip() for t in ktrims)
            ):
                errors.append(f"{mrel}: `vpic.known_trims` must be a non-empty list of strings")
            spref = vpic_cfg.get("strip_prefixes")
            if spref is not None and (not isinstance(spref, list) or any(not isinstance(p, str) for p in spref)):
                errors.append(f"{mrel}: `vpic.strip_prefixes` must be a list of strings")
            s2b = vpic_cfg.get("series_to_body")
            if s2b is not None and not isinstance(s2b, dict):
                errors.append(f"{mrel}: `vpic.series_to_body` must be a mapping")


def _audit_searches_and_model_rules(
    repo_root: Path,
    errors: list[str],
) -> tuple[dict[str, dict[str, Any]], dict[str, tuple[dict[str, Any], dict[str, Any]]], dict[str, list[tuple[dict[str, Any], dict[str, Any]]]]]:
    validated_model_paths: set[Path] = set()
    searches = reg.load_searches(repo_root)
    search_by_id: dict[str, tuple[dict[str, Any], dict[str, Any]]] = {}
    search_by_line: dict[str, list[tuple[dict[str, Any], dict[str, Any]]]] = defaultdict(list)

    for sid, scfg in sorted(searches.items()):
        if scfg.get("status") not in reg.SEARCH_STATUSES:
            errors.append(f"searches/{sid}.yaml: invalid status `{scfg.get('status')}`")
        site_cfg = scfg.get("site")
        if not isinstance(site_cfg, dict):
            errors.append(f"searches/{sid}.yaml: missing or invalid `site` mapping")
        else:
            if not isinstance(site_cfg.get("make"), str) or not site_cfg["make"].strip():
                errors.append(f"searches/{sid}.yaml: missing non-empty `site.make`")
            if not isinstance(site_cfg.get("model"), str) or not site_cfg["model"].strip():
                errors.append(f"searches/{sid}.yaml: missing non-empty `site.model`")
            yr_rng = site_cfg.get("year")
            if (
                not isinstance(yr_rng, list)
                or len(yr_rng) != 2
                or any(isinstance(x, bool) or not isinstance(x, int) for x in yr_rng)
                or yr_rng[0] > yr_rng[1]
            ):
                errors.append(f"searches/{sid}.yaml: `site.year` must be [from_year, to_year] integers")
        mc_cfg = scfg.get("mileage_confidence")
        if not isinstance(mc_cfg, dict):
            errors.append(f"searches/{sid}.yaml: missing or invalid `mileage_confidence` mapping")
        else:
            miss_mc = [k for k in ("full", "zero", "m", "s") if k not in mc_cfg]
            if miss_mc:
                errors.append(f"searches/{sid}.yaml: `mileage_confidence` missing keys {miss_mc}")
            else:
                try:
                    mc_full = float(mc_cfg["full"])
                    mc_zero = float(mc_cfg["zero"])
                    float(mc_cfg["m"])
                    mc_s = float(mc_cfg["s"])
                    if mc_full >= mc_zero or mc_s <= 0:
                        errors.append(f"searches/{sid}.yaml: invalid `mileage_confidence` bounds (full={mc_full}, zero={mc_zero}, s={mc_s})")
                except (TypeError, ValueError):
                    errors.append(f"searches/{sid}.yaml: non-numeric `mileage_confidence` parameter")
        try:
            mpath = resolve_model_rules_path(repo_root, str(scfg["model_rules"]))
            if not mpath.exists():
                errors.append(f"searches/{sid}.yaml: missing model_rules {mpath}")
                continue
            mcfg = mini_yaml.load_yaml_file(mpath)
            search_by_id[sid] = (scfg, mcfg)
            search_by_line[str(scfg["line"])].append((scfg, mcfg))
            if mpath not in validated_model_paths:
                validated_model_paths.add(mpath)
                _audit_model_rules_file(mpath, mcfg, repo_root, errors)
        except Exception as exc:
            errors.append(f"Failed loading searches/{sid}.yaml: {exc}")

    return searches, search_by_id, search_by_line


def _audit_state_caches(repo_root: Path, common_rules: dict[str, Any], errors: list[str]) -> None:
    reg_lots_for_audit = reg.load_all_lots(repo_root)
    excl_cache_path = repo_root / "state" / "excluded_lots.json"
    if excl_cache_path.exists():
        try:
            excl_data = json.loads(excl_cache_path.read_text(encoding="utf-8"))
        except Exception as exc:
            errors.append(f"state/excluded_lots.json: invalid JSON: {exc}")
        else:
            if not isinstance(excl_data, dict):
                errors.append("state/excluded_lots.json: root must be a JSON object")
            else:
                sv = excl_data.get("schema_version")
                if isinstance(sv, bool) or sv != 1:
                    errors.append(f"state/excluded_lots.json: expected schema_version=1, got {sv!r}")
                lots_obj = excl_data.get("lots")
                if not isinstance(lots_obj, dict):
                    errors.append("state/excluded_lots.json: `lots` must be a JSON object")
                else:
                    for lid, entry in lots_obj.items():
                        if not domain_rules.LOT_ID_RE.fullmatch(str(lid)):
                            errors.append(f"state/excluded_lots.json: invalid lot_id key `{lid}`")
                        if not isinstance(entry, dict):
                            errors.append(f"state/excluded_lots.json: entry `{lid}` must be an object")
                            continue
                        vin_val = entry.get("vin")
                        if vin_val is not None and not domain_rules.VIN_RE.fullmatch(str(vin_val).strip().upper()):
                            errors.append(f"state/excluded_lots.json: invalid VIN `{vin_val}` on lot `{lid}`")
                        rlot = reg_lots_for_audit.get(str(lid))
                        if (
                            rlot is not None
                            and rlot.get("decision") != "rejected"
                            and rlot.get("auction_state") not in reg.FINAL_AUCTION_STATES
                        ):
                            rlst = rlot.get("listing") or {}
                            if entry.get("seller_status") == "non_insurer" and rlst.get("seller_status") != "non_insurer":
                                errors.append(
                                    f"state/excluded_lots.json vs registry/lots/: active lot `{lid}` is confirmed "
                                    f"`non_insurer` in cache, but registry card still has `seller_status={rlst.get('seller_status')!r}`"
                                )
                            if (
                                entry.get("secondary_checked")
                                and domain_rules.check_damage_exclusions(
                                    entry.get("loss_type"), None, entry.get("secondary_damage"), common_rules, None
                                )[0]
                                and not rlst.get("secondary_checked")
                            ):
                                errors.append(
                                    f"state/excluded_lots.json vs registry/lots/: active lot `{lid}` has excluded "
                                    "secondary_damage in cache, but registry card still has `secondary_checked=false`"
                                )

    vpic_cache_path = repo_root / "state" / "vpic_cache.json"
    if vpic_cache_path.exists():
        try:
            vpic_data = json.loads(vpic_cache_path.read_text(encoding="utf-8"))
        except Exception as exc:
            errors.append(f"state/vpic_cache.json: invalid JSON: {exc}")
        else:
            if not isinstance(vpic_data, dict):
                errors.append("state/vpic_cache.json: root must be a JSON object")
            else:
                sv = vpic_data.get("schema_version")
                if isinstance(sv, bool) or sv != 1:
                    errors.append(f"state/vpic_cache.json: expected schema_version=1, got {sv!r}")
                entries_obj = vpic_data.get("entries")
                if not isinstance(entries_obj, dict):
                    errors.append("state/vpic_cache.json: `entries` must be a JSON object")
                else:
                    for key_k, entry in entries_obj.items():
                        if not isinstance(entry, dict) or not isinstance(entry.get("raw"), dict):
                            errors.append(f"state/vpic_cache.json: entry `{key_k}` must contain a `raw` object")
                            continue
                        f_at = entry.get("fetched_at")
                        if f_at is not None and not monitor_io.is_valid_iso_timestamp(f_at):
                            errors.append(f"state/vpic_cache.json: entry `{key_k}` has invalid `fetched_at`: {f_at!r}")
                        if not vin_validator._is_cacheable_vpic_raw(entry["raw"]):
                            errors.append(f"state/vpic_cache.json: entry `{key_k}` caches a fatal/incomplete NHTSA vPIC response")

    runs_cache_path = repo_root / "state" / "monitor_runs.json"
    if runs_cache_path.exists():
        try:
            runs_data = json.loads(runs_cache_path.read_text(encoding="utf-8"))
        except Exception as exc:
            errors.append(f"state/monitor_runs.json: invalid JSON: {exc}")
        else:
            if not isinstance(runs_data, dict):
                errors.append("state/monitor_runs.json: root must be a JSON object")
            else:
                sv = runs_data.get("schema_version")
                if isinstance(sv, bool) or sv != 1:
                    errors.append(f"state/monitor_runs.json: expected schema_version=1, got {sv!r}")
                runs_obj = runs_data.get("runs")
                if not isinstance(runs_obj, dict):
                    errors.append("state/monitor_runs.json: `runs` must be a JSON object")
                else:
                    for rsid, rval in runs_obj.items():
                        if not isinstance(rval, dict):
                            errors.append(f"state/monitor_runs.json: run `{rsid}` must be an object")
                            continue
                        if not isinstance(rval.get("line"), str) or not str(rval["line"]).strip():
                            errors.append(f"state/monitor_runs.json: run `{rsid}` missing non-empty `line`")
                        if not monitor_io.is_valid_iso_timestamp(rval.get("last_observed_at")):
                            errors.append(f"state/monitor_runs.json: run `{rsid}` invalid `last_observed_at`: {rval.get('last_observed_at')!r}")
                        for cnt_k in ("total_raw", "passed_count"):
                            cv = rval.get(cnt_k)
                            if isinstance(cv, bool) or not isinstance(cv, int) or cv < 0:
                                errors.append(f"state/monitor_runs.json: run `{rsid}` invalid `{cnt_k}`: {cv!r}")


def _audit_historical_snapshots(
    repo_root: Path,
    common_rules: dict[str, Any],
    search_by_id: dict[str, tuple[dict[str, Any], dict[str, Any]]],
    search_by_line: dict[str, list[tuple[dict[str, Any], dict[str, Any]]]],
    errors: list[str],
    warnings: list[str],
) -> None:
    expected_csv_cols = list(common_rules.get("csv_columns") or LEGACY_CSV_COLUMNS)
    allowed_csv_col_set = set(expected_csv_cols) | set(LEGACY_CSV_COLUMNS)
    core_csv_cols = {"lot_id", "vin", "mileage_k", "mileage_conf"}
    snap_root = repo_root / "snapshots"
    crlf_files: list[str] = []
    unverified_count = 0
    criteria_drift_rows = 0

    if snap_root.exists():
        for csv_path in sorted(snap_root.glob("*/*.csv")):
            snap_key = csv_path.parent.name
            if b"\r\n" in csv_path.read_bytes():
                crlf_files.append(csv_path.relative_to(repo_root).as_posix())
            with csv_path.open("r", encoding="utf-8", newline="") as f:
                reader = csv.DictReader(f)
                fieldnames = list(reader.fieldnames or [])
                rows = list(reader)
            if not fieldnames:
                errors.append(f"{csv_path.relative_to(repo_root)}: empty CSV header")
                continue
            if fieldnames != expected_csv_cols and fieldnames != LEGACY_CSV_COLUMNS:
                unknown_hdr = sorted(set(fieldnames) - allowed_csv_col_set)
                missing_core = sorted(core_csv_cols - set(fieldnames))
                if unknown_hdr:
                    errors.append(f"{csv_path.relative_to(repo_root)}: unexpected CSV columns {unknown_hdr}")
                if missing_core:
                    errors.append(f"{csv_path.relative_to(repo_root)}: CSV header missing core columns {missing_core}")
            lot_ids = [r.get("lot_id", "") for r in rows]
            if lot_ids != sorted(lot_ids):
                errors.append(f"{csv_path.relative_to(repo_root)}: rows not sorted by lot_id")
            matched = search_by_id.get(snap_key)
            if matched is None:
                line_matches = search_by_line.get(snap_key) or []
                active_matches = [m for m in line_matches if m[0].get("status") == "active"]
                matched = active_matches[0] if active_matches else (line_matches[0] if line_matches else None)
            if matched is None:
                warnings.append(f"{csv_path.relative_to(repo_root)}: archived snapshot `{snap_key}` has no search config")
                continue
            scfg, _mcfg = matched
            has_valid_mc = (
                isinstance(scfg.get("mileage_confidence"), dict)
                and all(k in scfg["mileage_confidence"] for k in ("full", "zero", "m", "s"))
            )
            for idx, r in enumerate(rows, start=2):
                lid = r.get("lot_id", "")
                vin = (r.get("vin") or "").strip().upper()
                if not domain_rules.LOT_ID_RE.fullmatch(lid):
                    errors.append(f"{csv_path.name}:{idx}: invalid lot_id `{lid}`")
                if not domain_rules.VIN_RE.fullmatch(vin):
                    errors.append(f"{csv_path.name}:{idx}: invalid VIN `{vin}`")
                try:
                    mk = int(r["mileage_k"])
                    mc = int(r["mileage_conf"])
                    if not (0 <= mc <= 100) or mk < 0:
                        errors.append(f"{csv_path.name}:{idx} ({lid}): out-of-range mileage fields")
                    elif has_valid_mc and mc != compute_mileage_conf(mk, scfg["mileage_confidence"]):
                        criteria_drift_rows += 1
                except Exception:
                    errors.append(f"{csv_path.name}:{idx} ({lid}): invalid mileage fields")
                if r.get("seller_status") == "unverified":
                    unverified_count += 1
                excl, _reason = domain_rules.check_damage_exclusions(None, r.get("damage"), r.get("secondary_damage"), common_rules, scfg)
                if excl:
                    criteria_drift_rows += 1

    if crlf_files:
        warnings.append(f"{len(crlf_files)} legacy snapshot CSV files use CRLF line endings (new snapshots use LF).")
    if unverified_count:
        warnings.append(f"{unverified_count} historical snapshot rows had `seller_status: unverified`.")
    if criteria_drift_rows:
        warnings.append(f"{criteria_drift_rows} historical snapshot rows differ from current search criteria (archived snapshots are immutable).")


def cmd_audit(args: argparse.Namespace) -> int:
    repo_root = Path(args.repo_root).resolve()
    errors: list[str] = []
    warnings: list[str] = []

    common_rules = _audit_common_rules(repo_root, errors)
    searches, search_by_id, search_by_line = _audit_searches_and_model_rules(repo_root, errors)
    _audit_state_caches(repo_root, common_rules, errors)
    _audit_historical_snapshots(repo_root, common_rules, search_by_id, search_by_line, errors, warnings)

    summary = {
        "status": "ok" if not errors else "failed",
        "active_searches": sorted(sid for sid, c in searches.items() if c.get("status") == "active"),
        "suspended_searches": sorted(sid for sid, c in searches.items() if c.get("status") == "suspended"),
        "draft_searches": sorted(sid for sid, c in searches.items() if c.get("status") == "draft"),
        "errors_count": len(errors),
        "warnings_count": len(warnings),
        "errors": errors,
        "warnings": warnings,
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return EXIT_OK if not errors else EXIT_AUDIT_FAIL


# ---------------------------------------------------------------------------
# CLI entry point
# ---------------------------------------------------------------------------

def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Deterministic agent-first monitoring CLI for AmberFoundry/auctioneer.")
    p.add_argument("--repo-root", default=str(REPO_ROOT_DEFAULT), help="Path to auctioneer repo root")
    sub = p.add_subparsers(dest="command", required=True)

    sp_plan = sub.add_parser("plan", help="Validate raw search JSON/TSV and emit minimal detail_urls to open.")
    sp_plan.add_argument("--search", required=True, help="Search id (matches searches/<id>.yaml)")
    sp_plan.add_argument("--raw", required=True, help="Path to raw search JSON or TSV")
    sp_plan.add_argument("--out", help="Optional output path for plan JSON")
    sp_plan.add_argument("--vpic-mode", choices=vin_validator.VPIC_MODES, default="auto", help="NHTSA vPIC fallback mode (default: auto)")
    sp_plan.add_argument("--refresh-vpic", action="store_true", help="Ignore VDS cache and re-query NHTSA vPIC")
    sp_plan.add_argument("--allow-suspended", action="store_true", help="Allow running on suspended/retired search")
    sp_plan.set_defaults(func=cmd_plan)

    sp_build = sub.add_parser("build", help="Read-only: merge details, filter, compute diff, and emit snapshot/cache deltas into build_report.json.")
    sp_build.add_argument("--search", required=True, help="Search id")
    sp_build.add_argument("--raw", required=True, help="Path to raw search JSON or TSV")
    sp_build.add_argument("--details", help="Optional path to raw lot details JSON or TSV")
    sp_build.add_argument("--plan", help="Optional path to plan JSON from `plan` (reuses vpic_cache_delta without duplicate HTTP calls)")
    sp_build.add_argument("--timestamp", help="UTC snapshot timestamp YYYY-MM-DDTHHMMZ (defaults to observed_at)")
    sp_build.add_argument("--write-snapshot", action="store_true", help="Instruct publish to write CSV snapshot into snapshots/<search_id>/")
    sp_build.add_argument("--skip-unchanged", action="store_true", help="Instruct publish to skip writing snapshot if identical to latest CSV")
    sp_build.add_argument("--update-cache", action="store_true", help="Emit excluded detail-verified lots delta for publish to merge into state/excluded_lots.json")
    sp_build.add_argument("--vpic-mode", choices=vin_validator.VPIC_MODES, default="auto", help="NHTSA vPIC fallback mode (default: auto)")
    sp_build.add_argument("--refresh-vpic", action="store_true", help="Ignore VDS cache and re-query NHTSA vPIC")
    sp_build.add_argument(
        "--allow-incomplete-details",
        action="store_true",
        help="Opt-in override: allow building snapshot even when plan.detail_urls is not fully covered by --details",
    )
    sp_build.add_argument("--allow-suspended", action="store_true")
    sp_build.add_argument("--out", help="Output path for build_report.json")
    sp_build.set_defaults(func=cmd_build)

    sp_pub = sub.add_parser("publish", help="Write local snapshot/caches/registry MONITOR updates and emit modified_files (no git).")
    sp_pub.add_argument("--report", required=True, help="Path to build_report.json from `build`")
    sp_pub.add_argument("--dry-run", action="store_true", help="Preview local publish actions without modifying any files")
    sp_pub.add_argument("--out", help="Optional output path for publish_report.json (consumable by git_sync.py publish --zone core --from-report)")
    sp_pub.add_argument("--allow-suspended", action="store_true")
    sp_pub.set_defaults(func=cmd_publish)

    sp_aud = sub.add_parser("audit", help="Audit rules, searches, and historical snapshots.")
    sp_aud.add_argument("--offline", action="store_true", help="Kept for CLI compatibility (audit is always local)")
    sp_aud.set_defaults(func=cmd_audit)

    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except FileNotFoundError as exc:
        print(f"[error] {exc}", file=sys.stderr)
        return EXIT_ERROR
    except Exception as exc:
        print(f"[error] {type(exc).__name__}: {exc}", file=sys.stderr)
        return EXIT_ERROR


if __name__ == "__main__":
    sys.exit(main())
