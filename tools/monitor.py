#!/usr/bin/env python3
"""Deterministic agent-first monitoring CLI for AmberFoundry/auctioneer.

Subcommands:
  plan        Validate raw search JSON, run phase-1 filters & cache lookup, emit minimal detail_urls.
  build       Merge lot details, run full filters/VIN/diff, write LF CSV snapshot & update cache.
  publish     Idempotently commit snapshot+cache to main and open PRs on lot/<lot_id> branches.
  init-cache  Bootstrap state/lot_facts.json from existing snapshots and lot/* branches.
  audit       Audit rules, searches, snapshots, and (when online) PRs/branches against AGENTS/MONITORING.

Exit codes:
  0  Success
  1  Configuration, argument, or runtime error
  2  Incomplete search collection (All (N) mismatch)
  3  Site blocked / Cloudflare / CAPTCHA challenge (stop immediately)
  4  Site layout error / invalid raw payload
  5  Audit found policy or data errors
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

# Allow running directly via `python3 tools/monitor.py` or importing as `tools.monitor`
SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT_DEFAULT = SCRIPT_DIR.parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from mini_yaml import load_yaml_file, load_yaml_text  # noqa: E402

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_INCOMPLETE = 2
EXIT_BLOCKED = 3
EXIT_LAYOUT = 4
EXIT_AUDIT_FAIL = 5

LOT_ID_RE = re.compile(r"^[01]-\d+$")
VIN_RE = re.compile(r"^[A-HJ-NPR-Z0-9]{17}$")
STATE_SUFFIX_RE = re.compile(r"\s*\([A-Z]{2}\)\s*$")
CARD_FRONTMATTER_RE = re.compile(r"^---\n(.*?)\n---", re.S)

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
    ref = Path(raw_ref)
    candidate = ref if ref.is_absolute() else (repo_root / ref)
    if candidate.suffix == ".md":
        yaml_sibling = candidate.with_suffix(".yaml")
        if yaml_sibling.exists():
            return yaml_sibling
    return candidate


def load_configs(repo_root: Path, search_id: str) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    common_path = repo_root / "rules" / "common.yaml"
    search_path = repo_root / "searches" / f"{search_id}.yaml"
    if not common_path.exists():
        raise FileNotFoundError(f"Missing common rules: {common_path}")
    if not search_path.exists():
        raise FileNotFoundError(f"Missing search config: {search_path}")
    common_rules = load_yaml_file(common_path)
    search_cfg = load_yaml_file(search_path)
    model_path = resolve_model_rules_path(repo_root, str(search_cfg["model_rules"]))
    if not model_path.exists():
        raise FileNotFoundError(f"Missing model rules: {model_path}")
    model_rules = load_yaml_file(model_path)
    return common_rules, search_cfg, model_rules


# ---------------------------------------------------------------------------
# Deterministic domain logic (mileage, VIN, sale_doc, seller, damage)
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
            "year_from_vin": None,
            "formatted_trim": "unknown",
            "confidence": "unknown",
            "unknown_vin": True,
            "vin_power_mismatch": False,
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

    positions = [int(p) for p in model_rules.get("vin_positions", [])]
    code = "".join(vin_clean[p - 1] for p in positions)
    vin_map = {str(k).upper(): v for k, v in (model_rules.get("vin_map") or {}).items()}
    entry = vin_map.get(code)

    low_as_unknown = bool(model_rules.get("low_confidence_as_unknown", True))
    trim_fmt = str(model_rules.get("trim_format", "{trim}"))

    if not entry:
        trim = "unknown"
        engine = None
        body = None
        drive = None
        confidence = "unknown"
        unknown_vin = True
        formatted_trim = "unknown"
        warnings.append(f"Код VIN `{code}` (позиции {positions}) отсутствует в таблице правил.")
    else:
        raw_trim = str(entry.get("trim", "unknown"))
        engine = entry.get("engine")
        body = entry.get("body")
        drive = entry.get("drive")
        confidence = str(entry.get("confidence", "unknown"))
        is_low = confidence in ("low", "unknown") or raw_trim == "unknown"
        unknown_vin = is_low and low_as_unknown
        if unknown_vin:
            trim = "unknown"
            formatted_trim = "unknown"
            warnings.append(
                f"Код VIN `{code}` имеет низкую/неизвестную уверенность (`{confidence}`); требуется ручная проверка."
            )
        else:
            trim = raw_trim
            formatted_trim = trim_fmt.format(trim=trim, engine=engine or "").strip()

    # Cross-check engine against horsepower from listing
    power_map = {int(k): str(v) for k, v in (model_rules.get("power_hp_to_engine") or {}).items()}
    hp_engine = power_map.get(int(horsepower)) if horsepower is not None else None
    vin_power_mismatch = False
    if hp_engine and engine and hp_engine != engine:
        vin_power_mismatch = True
        warnings.append(
            f"Конфликт VIN и мощности выдачи: VIN указывает `{engine}`, а мощность `{horsepower}HP` соответствует `{hp_engine}`."
        )
    elif hp_engine and not engine:
        # Useful hint for excluded engines (e.g. 362HP hybrid on Q5) even if VIN code was unseen
        engine = hp_engine

    return {
        "valid": True,
        "code": code,
        "trim": trim,
        "engine": engine,
        "body": body,
        "drive": drive,
        "year_from_vin": year_from_vin,
        "formatted_trim": formatted_trim,
        "confidence": confidence,
        "unknown_vin": unknown_vin,
        "vin_power_mismatch": vin_power_mismatch,
        "warnings": warnings,
    }


def classify_sale_doc(sale_doc: str | None, common_rules: dict[str, Any]) -> str:
    raw = (sale_doc or "").strip()
    if not raw or raw in ("---", "N/A", "No information"):
        return "unverified"
    base = STATE_SUFFIX_RE.sub("", raw).strip()
    doc_rules = common_rules.get("sale_documents", {})

    for pat in doc_rules.get("parts_only_patterns", []):
        if re.search(pat, base):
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
        return {
            "decision": "needs_detail",
            "seller_status": "unverified",
            "seller_normalized": "---",
            "flags": ["seller_unverified"],
            "exclude_reason": None,
        }

    # Explicit non-insurer keyword check (unless literally "Insurance Company")
    if low not in generic_names and low not in likely_names:
        for kw in non_insurer_kws:
            if kw in low:
                return {
                    "decision": "exclude",
                    "seller_status": "non_insurer",
                    "seller_normalized": raw,
                    "flags": [],
                    "exclude_reason": f"seller_non_insurer:{kw}",
                }

    # Blue Approved checkmark check (rules/common.md §1)
    if seller_approved is False:
        return {
            "decision": "exclude",
            "seller_status": "non_insurer",
            "seller_normalized": raw,
            "flags": [],
            "exclude_reason": "seller_not_approved",
        }

    if low in likely_names:
        if seller_approved is not True:
            return {
                "decision": "exclude",
                "seller_status": "non_insurer",
                "seller_normalized": raw,
                "flags": [],
                "exclude_reason": "seller_no_info_not_approved",
            }
        # rules/common.md §1-2: "No information" with blue checkmark -> keep as likely_insurance if salvage/parts_only/unverified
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

    # Named insurer or "Insurance Company"
    if seller_approved is None:
        # Badge wasn't determinable from listing — verify on lot detail page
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


def check_damage_exclusions(
    loss_type: str | None,
    primary_damage: str | None,
    secondary_damage: str | None,
    common_rules: dict[str, Any],
    search_cfg: dict[str, Any],
) -> tuple[bool, str | None]:
    keywords = list(
        dict.fromkeys(
            [str(k) for k in common_rules.get("exclude_damage", [])]
            + [str(k) for k in search_cfg.get("exclude_damage", [])]
        )
    )
    fields = [
        ("loss", loss_type or ""),
        ("primary", primary_damage or ""),
        ("secondary", secondary_damage or ""),
    ]
    for source, text in fields:
        if not text:
            continue
        for kw in keywords:
            if re.search(rf"\b{re.escape(kw)}\b", text, re.I):
                return True, f"damage_{source}:{kw.lower()}"
    return False, None


def check_search_vehicle_filters(
    decoded: dict[str, Any],
    search_cfg: dict[str, Any],
    year: int | None,
    mileage_k: int | None,
) -> str | None:
    site_cfg = search_cfg.get("site") or {}
    year_range = site_cfg.get("year")
    if year_range and year is not None:
        if not (int(year_range[0]) <= int(year) <= int(year_range[1])):
            return f"year_out_of_range:{year}"

    odo_range = site_cfg.get("odometer_mi")
    if odo_range and mileage_k is not None:
        max_k = int(odo_range[1]) // 1000
        if mileage_k > max_k:
            return f"mileage_over_max:{mileage_k}k"

    # Body exclusions (e.g., Sportback on Q5)
    body_cfg = search_cfg.get("body") or {}
    body_exclude = {str(b).lower() for b in body_cfg.get("exclude", [])}
    if decoded.get("body") and str(decoded["body"]).lower() in body_exclude:
        return f"body_excluded:{decoded['body']}"

    # Drive filter (e.g., AWD on Tiguan)
    req_drive = site_cfg.get("drive")
    if req_drive and decoded.get("drive") and str(decoded["drive"]).lower() not in ("unknown", str(req_drive).lower()):
        return f"drive_excluded:{decoded['drive']}"

    # Engine filters
    eng_cfg = search_cfg.get("engine") or {}
    eng_exclude = {str(e).lower() for e in eng_cfg.get("exclude", [])}
    eng_include = {str(e).lower() for e in eng_cfg.get("include", [])}
    eng = decoded.get("engine")
    if eng:
        if str(eng).lower() in eng_exclude:
            return f"engine_excluded:{eng}"
        if eng_include and str(eng).lower() not in eng_include:
            return f"engine_not_included:{eng}"

    # Trim filters: unknown_vin / trim=="unknown" is KEPT with flag (never silently dropped)
    trims_cfg = search_cfg.get("trims") or {}
    trims_exclude = {str(t).lower() for t in trims_cfg.get("exclude", [])}
    trims_include = {str(t).lower() for t in trims_cfg.get("include", [])}
    trim = decoded.get("trim")
    if trim and trim != "unknown":
        if str(trim).lower() in trims_exclude:
            return f"trim_excluded:{trim}"
        if trims_include and str(trim).lower() not in trims_include:
            return f"trim_not_included:{trim}"

    return None


# ---------------------------------------------------------------------------
# Repository state: lot_facts cache, known PR/branch/VIN index, snapshots
# ---------------------------------------------------------------------------

def load_lot_facts_cache(cache_path: Path) -> dict[str, Any]:
    if not cache_path.exists():
        return {"schema_version": 1, "updated_at": None, "lots": {}}
    return json.loads(cache_path.read_text(encoding="utf-8"))


def save_lot_facts_cache(cache_path: Path, cache: dict[str, Any]) -> None:
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    cache["updated_at"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    # Deterministic sorted keys for clean git diffs
    ordered = {
        "schema_version": cache.get("schema_version", 1),
        "updated_at": cache["updated_at"],
        "lots": dict(sorted((cache.get("lots") or {}).items())),
    }
    cache_path.write_text(json.dumps(ordered, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def run_cmd(args: list[str], cwd: Path, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(args, cwd=str(cwd), text=True, capture_output=True, check=check)


def _snapshot_lot_vin_map(repo_root: Path) -> dict[str, str]:
    """Build lot_id -> VIN lookup from all existing CSV snapshots + state/lot_facts.json."""
    mapping: dict[str, str] = {}
    cache_path = repo_root / "state" / "lot_facts.json"
    if cache_path.exists():
        try:
            cache = load_lot_facts_cache(cache_path)
            for lid, info in (cache.get("lots") or {}).items():
                if info.get("vin"):
                    mapping[lid] = str(info["vin"]).upper()
        except Exception:
            pass
    snap_root = repo_root / "snapshots"
    if snap_root.exists():
        for csv_path in sorted(snap_root.glob("*/*.csv")):
            with csv_path.open("r", encoding="utf-8", newline="") as f:
                for row in csv.DictReader(f):
                    lid = (row.get("lot_id") or "").strip()
                    vin = (row.get("vin") or "").strip().upper()
                    if lid and VIN_RE.fullmatch(vin):
                        mapping[lid] = vin
    return mapping


def _extract_vin_from_branch(repo_root: Path, ref: str) -> str | None:
    try:
        files = run_cmd(["git", "ls-tree", "-r", "--name-only", ref], repo_root).stdout.splitlines()
        reg = [f for f in files if f.startswith("registry/") and f.endswith(".md")]
        if not reg:
            return None
        content = run_cmd(["git", "show", f"{ref}:{reg[0]}"], repo_root).stdout
        m = re.search(r"^vin:\s*([A-HJ-NPR-Z0-9]{17})\s*$", content, re.M)
        return m.group(1).upper() if m else None
    except subprocess.CalledProcessError:
        return None


def load_known_index(
    repo_root: Path,
    offline: bool = False,
    known_index_path: Path | None = None,
) -> dict[str, Any]:
    """Build authoritative index of all historical lots and VINs.

    Checks:
      1) GitHub PRs (OPEN, MERGED, CLOSED) via `gh pr list --state all` (unless offline)
      2) Remote & local `lot/*` branches
      3) Committed `registry/*/*.md` cards in `main`
      4) Snapshot + cache `lot_id -> VIN` lookup (recovers VINs of closed PRs whose branches were deleted)
    """
    if known_index_path is not None:
        return json.loads(known_index_path.read_text(encoding="utf-8"))

    lot_to_vin = _snapshot_lot_vin_map(repo_root)
    lots_seen: dict[str, dict[str, Any]] = {}
    vins_seen: dict[str, list[dict[str, Any]]] = defaultdict(list)

    def record(lot_id: str, state: str, source: str, pr_number: int | None = None, vin: str | None = None) -> None:
        resolved_vin = (vin or lot_to_vin.get(lot_id) or "").upper() or None
        existing = lots_seen.get(lot_id)
        entry = {
            "lot_id": lot_id,
            "state": state,
            "source": source,
            "pr_number": pr_number,
            "vin": resolved_vin,
        }
        # Prefer PR record over plain branch record
        if not existing or (existing.get("pr_number") is None and pr_number is not None):
            lots_seen[lot_id] = entry
        elif resolved_vin and not existing.get("vin"):
            existing["vin"] = resolved_vin

    # 1. Registry cards already merged into main
    reg_root = repo_root / "registry"
    if reg_root.exists():
        for md in reg_root.glob("*/*.md"):
            lid = md.stem
            if LOT_ID_RE.fullmatch(lid):
                content = md.read_text(encoding="utf-8")
                m = re.search(r"^vin:\s*([A-HJ-NPR-Z0-9]{17})\s*$", content, re.M)
                record(lid, "MERGED", "registry", vin=m.group(1) if m else None)

    # 2. Local and remote lot/* branches
    try:
        refs = run_cmd(
            ["git", "for-each-ref", "--format=%(refname:short)", "refs/heads/lot/", "refs/remotes/origin/lot/"],
            repo_root,
        ).stdout.splitlines()
        for ref in refs:
            lid = ref.split("lot/", 1)[-1]
            if LOT_ID_RE.fullmatch(lid):
                vin = lot_to_vin.get(lid) or _extract_vin_from_branch(repo_root, ref)
                record(lid, "BRANCH", f"git:{ref}", vin=vin)
    except subprocess.CalledProcessError:
        pass

    # 3. GitHub PRs (all states)
    if not offline:
        try:
            proc = run_cmd(
                [
                    "gh",
                    "pr",
                    "list",
                    "--state",
                    "all",
                    "--limit",
                    "1000",
                    "--json",
                    "number,state,headRefName,title,labels",
                ],
                repo_root,
            )
            prs = json.loads(proc.stdout or "[]")
            for pr in prs:
                head = pr.get("headRefName") or ""
                if not head.startswith("lot/"):
                    continue
                lid = head[len("lot/") :]
                if not LOT_ID_RE.fullmatch(lid):
                    continue
                state = str(pr.get("state") or "UNKNOWN").upper()
                vin = lot_to_vin.get(lid)
                record(lid, state, "github_pr", pr_number=pr.get("number"), vin=vin)
        except (subprocess.CalledProcessError, FileNotFoundError) as exc:
            print(f"[warn] Could not query GitHub PRs via gh: {exc}", file=sys.stderr)

    for lid, info in lots_seen.items():
        if info.get("vin"):
            vins_seen[info["vin"]].append(info)

    return {
        "lots": lots_seen,
        "vins": dict(vins_seen),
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
# Flexible raw input loading (JSON from JS extractor OR compact TSV from no-JS browsers)
# ---------------------------------------------------------------------------

def _parse_bool_tri(val: Any) -> bool | None:
    if isinstance(val, bool):
        return val
    if val is None:
        return None
    s = str(val).strip().lower()
    if s in ("true", "yes", "y", "1"):
        return True
    if s in ("false", "no", "n", "0"):
        return False
    return None


def _parse_usd_int(val: Any) -> int | None:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        return int(round(val))
    s = str(val).strip()
    if not s or s in ("-", "—", "N/A", "null", "none"):
        return None
    m = re.search(r"([\d,]+)", s)
    return int(m.group(1).replace(",", "")) if m else None


def _parse_hp_int(val: Any) -> int | None:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        return int(val)
    m = re.search(r"(\d{2,3})", str(val))
    return int(m.group(1)) if m else None


def _parse_est_range(val: Any) -> tuple[int | None, int | None]:
    if not val:
        return None, None
    nums = re.findall(r"(\d[\d,]*)", str(val))
    if len(nums) >= 2:
        return int(nums[0].replace(",", "")), int(nums[1].replace(",", ""))
    return None, None


def _parse_mileage_str(val: Any) -> tuple[int | None, float | None, str | None]:
    if val is None or val == "":
        return None, None, None
    if isinstance(val, (int, float)):
        if val >= 1000:
            return int(round(val)), None, None
        return None, float(val), None
    s = str(val).strip()
    if not s or s in ("-", "—", "N/A"):
        return None, None, None
    odo_status: str | None = None
    sm = re.search(r"\b(Not Actual|Actual|Exempt|Exceeds Mechanical Limits|Unknown)\b", s, re.I)
    if sm:
        odo_status = sm.group(1)
    km = re.search(r"(\d+(?:\.\d+)?)\s*k\b", s, re.I)
    if km:
        return None, float(km.group(1)), odo_status
    nm = re.search(r"(\d[\d,]*)", s)
    if nm:
        num = int(nm.group(1).replace(",", ""))
        if num >= 1000 or re.search(r"\bmi(?:les)?\b", s, re.I):
            return num, None, odo_status
        return None, float(num), odo_status
    return None, None, odo_status


def normalize_auction_start_gmt(raw: Any) -> str | None:
    if not raw:
        return None
    s = str(raw).strip()
    if not s or s.upper() in ("TBD", "N/A", "-", "—"):
        return None
    # ISO / YYYY-MM-DD HH:MM with optional GMT+N / UTC-N / Z
    m = re.match(
        r"^(\d{4}-\d{2}-\d{2})[ T](\d{2}:\d{2})(?::\d{2})?\s*(?:Z|(?:GMT|UTC)\s*([+-]\d{1,2})?)?$",
        s,
        re.I,
    )
    if m:
        dt = datetime.strptime(f"{m.group(1)} {m.group(2)}", "%Y-%m-%d %H:%M").replace(tzinfo=timezone.utc)
        if m.group(3):
            dt = dt - timedelta(hours=int(m.group(3)))
        return dt.strftime("%Y-%m-%d %H:%M")
    # Text date with explicit GMT/UTC offset, e.g. "Dec 23, 2026 16:00 GMT+1"
    gm = re.search(r"(?:GMT|UTC)\s*([+-]\d{1,2})?", s, re.I)
    if gm:
        offset = int(gm.group(1)) if gm.group(1) else 0
        cleaned = re.sub(r"\s*(?:GMT|UTC)\s*[+-]?\d{0,2}\s*$", "", s, flags=re.I).strip().rstrip(",")
        for fmt in ("%b %d, %Y %H:%M", "%d %b %Y %H:%M", "%d %b %Y, %H:%M", "%B %d, %Y %H:%M"):
            try:
                dt = datetime.strptime(cleaned, fmt).replace(tzinfo=timezone.utc) - timedelta(hours=offset)
                return dt.strftime("%Y-%m-%d %H:%M")
            except ValueError:
                continue
    return s


def _normalize_raw_lot_record(rec: dict[str, Any]) -> dict[str, Any]:
    out = dict(rec)
    if "lot_id" in out and out["lot_id"] is not None:
        out["lot_id"] = str(out["lot_id"]).strip()
    if "vin" in out and out["vin"] is not None:
        out["vin"] = str(out["vin"]).strip().upper()
    if "year" in out and out["year"] not in (None, ""):
        try:
            out["year"] = int(out["year"])
        except (TypeError, ValueError):
            out["year"] = None
    if out.get("horsepower") is None and out.get("hp") not in (None, ""):
        out["horsepower"] = _parse_hp_int(out.get("hp"))
    elif out.get("horsepower") not in (None, ""):
        out["horsepower"] = _parse_hp_int(out.get("horsepower"))

    if out.get("mileage") not in (None, "") and out.get("odometer_mi") is None and out.get("mileage_k") is None:
        omi, mk, ost = _parse_mileage_str(out.get("mileage"))
        out["odometer_mi"] = omi
        out["mileage_k"] = mk
        if ost and not out.get("odometer_status"):
            out["odometer_status"] = ost
    else:
        if isinstance(out.get("odometer_mi"), str):
            omi, mk, ost = _parse_mileage_str(out["odometer_mi"])
            out["odometer_mi"] = omi
            if mk is not None and out.get("mileage_k") is None:
                out["mileage_k"] = mk
            if ost and not out.get("odometer_status"):
                out["odometer_status"] = ost
        if isinstance(out.get("mileage_k"), str):
            omi, mk, ost = _parse_mileage_str(out["mileage_k"])
            out["mileage_k"] = mk
            if omi is not None and out.get("odometer_mi") is None:
                out["odometer_mi"] = omi
            if ost and not out.get("odometer_status"):
                out["odometer_status"] = ost

    if "seller_approved" in out:
        out["seller_approved"] = _parse_bool_tri(out["seller_approved"])
    if "export_ok" in out:
        out["export_ok"] = _parse_bool_tri(out["export_ok"])

    if out.get("est") not in (None, "") and out.get("est_min_usd") is None and out.get("est_max_usd") is None:
        emin, emax = _parse_est_range(out["est"])
        out["est_min_usd"] = emin
        out["est_max_usd"] = emax
    else:
        if "est_min_usd" in out:
            out["est_min_usd"] = _parse_usd_int(out["est_min_usd"])
        if "est_max_usd" in out:
            out["est_max_usd"] = _parse_usd_int(out["est_max_usd"])

    if out.get("current_bid_usd") is None and out.get("bid") not in (None, ""):
        out["current_bid_usd"] = _parse_usd_int(out["bid"])
    elif "current_bid_usd" in out:
        out["current_bid_usd"] = _parse_usd_int(out["current_bid_usd"])

    if out.get("buy_now_usd") is None and out.get("buy_now") not in (None, ""):
        out["buy_now_usd"] = _parse_usd_int(out["buy_now"])
    elif "buy_now_usd" in out:
        out["buy_now_usd"] = _parse_usd_int(out["buy_now_usd"])

    raw_start = out.get("auction_start_gmt") or out.get("auction_start")
    if raw_start:
        out["auction_start_gmt"] = normalize_auction_start_gmt(raw_start)

    # Normalize empty strings on optional text fields to None
    for fld in ("secondary_damage", "loss_type", "primary_damage", "airbags", "keys", "odometer_status", "sale_status", "url", "vehicle_status"):
        if fld in out and isinstance(out[fld], str) and out[fld].strip() == "":
            out[fld] = None

    return out


def _parse_tsv_with_meta(text: str) -> tuple[dict[str, str], list[dict[str, str]]]:
    meta: dict[str, str] = {}
    data_lines: list[str] = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith("#"):
            # Parse `# key=value key2=value2` metadata headers
            for m in re.finditer(r"(\w+)=([^\s#]+)", stripped[1:]):
                meta[m.group(1)] = m.group(2)
            continue
        data_lines.append(line)
    if not data_lines:
        return meta, []
    reader = csv.DictReader(data_lines, delimiter="\t")
    rows = [{(k or "").strip(): (v or "").strip() for k, v in row.items()} for row in reader]
    return meta, rows


def load_raw_search_input(path: Path) -> dict[str, Any]:
    text = path.read_text(encoding="utf-8")
    stripped = text.lstrip()
    if path.suffix.lower() == ".tsv" or (not stripped.startswith("{") and not stripped.startswith("[")):
        meta, rows = _parse_tsv_with_meta(text)
        counter_val = meta.get("counter_after") or meta.get("all") or meta.get("count")
        raw: dict[str, Any] = {
            "schema_version": 1,
            "status": meta.get("status", "ok"),
            "reason": meta.get("reason"),
            "calibrated": False,
            "source_mode": "tsv",
            "search_url": meta.get("search_url", ""),
            "observed_at": meta.get("observed_at") or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "counter_before": int(meta["counter_before"]) if meta.get("counter_before") else (int(counter_val) if counter_val else None),
            "counter_after": int(counter_val) if counter_val else None,
            "lots": [_normalize_raw_lot_record(r) for r in rows],
        }
        return raw

    raw = json.loads(text)
    if isinstance(raw, dict) and isinstance(raw.get("lots"), list):
        raw["lots"] = [_normalize_raw_lot_record(r) if isinstance(r, dict) else r for r in raw["lots"]]
    return raw


def load_raw_details_input(path: Path) -> dict[str, Any]:
    text = path.read_text(encoding="utf-8")
    stripped = text.lstrip()
    if path.suffix.lower() == ".tsv" or (not stripped.startswith("{") and not stripped.startswith("[")):
        meta, rows = _parse_tsv_with_meta(text)
        lots = []
        for r in rows:
            norm = _normalize_raw_lot_record(r)
            if "vehicle_status" not in norm and norm.get("status") not in ("ok", "blocked", "not_found", "layout_error", None):
                norm["vehicle_status"] = norm.pop("status")
            norm.setdefault("status", "ok")
            if norm.get("odometer") not in (None, "") and norm.get("odometer_mi") is None:
                omi, _mk, ost = _parse_mileage_str(norm.get("odometer"))
                norm["odometer_mi"] = omi
                if ost and not norm.get("odometer_status"):
                    norm["odometer_status"] = ost
            lots.append(norm)
        return {
            "schema_version": 1,
            "observed_at": meta.get("observed_at") or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "lots": lots,
        }

    det = json.loads(text)
    if isinstance(det, dict) and isinstance(det.get("lots"), list):
        norm_lots = []
        for r in det["lots"]:
            if not isinstance(r, dict):
                norm_lots.append(r)
                continue
            status_val = r.get("status")
            nr = _normalize_raw_lot_record(r)
            if status_val is not None:
                nr["status"] = status_val
            norm_lots.append(nr)
        det["lots"] = norm_lots
    return det


# ---------------------------------------------------------------------------
# Core evaluation pipeline (shared by `plan` and `build`)
# ---------------------------------------------------------------------------

def validate_raw_search(raw: dict[str, Any]) -> tuple[int, str | None]:
    if not isinstance(raw, dict):
        return EXIT_LAYOUT, "Сырой JSON выдачи должен быть объектом."
    status = raw.get("status")
    if status == "blocked":
        return EXIT_BLOCKED, raw.get("reason") or "Сайт заблокировал доступ / обнаружена капча."
    if status == "layout_error":
        return EXIT_LAYOUT, raw.get("reason") or "Ошибка разметки сайта (layout_error)."
    if status == "incomplete":
        return EXIT_INCOMPLETE, raw.get("reason") or "Неполный сбор выдачи (All (N) не совпал)."
    if status != "ok":
        return EXIT_LAYOUT, f"Неожиданный статус сырой выдачи: {status!r}"

    lots = raw.get("lots")
    if not isinstance(lots, list):
        return EXIT_LAYOUT, "Поле `lots` отсутствует или не является массивом."

    counter_after = raw.get("counter_after")
    if raw.get("source_mode") == "tsv" and counter_after is None:
        return (
            EXIT_INCOMPLETE,
            "В TSV-выгрузке не указан заголовок `# all=<N>` (или `# counter_after=<N>`) со счётчиком All (N).",
        )
    if counter_after is not None:
        unique_ids = {l.get("lot_id") for l in lots if isinstance(l, dict) and l.get("lot_id")}
        if len(unique_ids) != int(counter_after):
            return (
                EXIT_INCOMPLETE,
                f"Неполный сбор: уникальных карточек {len(unique_ids)}, счётчик All ({counter_after}).",
            )
    return EXIT_OK, None


def format_damage_combined(loss_type: str | None, primary_damage: str | None) -> str:
    loss = (loss_type or "").strip()
    prim = (primary_damage or "").strip()
    if loss and prim and loss.lower() not in prim.lower():
        return f"{loss} | {prim}"
    return prim or loss or "No information"


def evaluate_lots(
    raw: dict[str, Any],
    common_rules: dict[str, Any],
    search_cfg: dict[str, Any],
    model_rules: dict[str, Any],
    cache: dict[str, Any],
    known_index: dict[str, Any],
    details_map: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    details_map = details_map or {}
    cache_lots = cache.get("lots") or {}
    known_lots = known_index.get("lots") or {}
    known_vins = known_index.get("vins") or {}
    rounding = str((common_rules.get("mileage") or {}).get("rounding", "nearest"))
    suspicious_odo = {s.lower() for s in (common_rules.get("mileage") or {}).get("suspicious_odometer_statuses", [])}

    # Deduplicate raw lots by lot_id while preserving order
    dedup_raw: dict[str, dict[str, Any]] = {}
    for item in raw.get("lots") or []:
        lid = str(item.get("lot_id") or "").strip()
        if lid and lid not in dedup_raw:
            dedup_raw[lid] = item

    funnel: Counter[str] = Counter()
    passing: list[dict[str, Any]] = []
    detail_urls: list[dict[str, Any]] = []
    cached_hits = 0
    skipped_rejected_vins: list[dict[str, Any]] = []
    relisted_active_vins: list[dict[str, Any]] = []
    unknown_vin_codes: list[dict[str, Any]] = []
    vin_power_mismatches: list[dict[str, Any]] = []
    unverified_sellers: list[str] = []

    for lot_id in sorted(dedup_raw.keys()):
        item = dedup_raw[lot_id]
        detail = details_map.get(lot_id) if details_map.get(lot_id, {}).get("status") == "ok" else None
        cached = cache_lots.get(lot_id)

        vin = ((detail or {}).get("vin") or item.get("vin") or "").strip().upper()
        auction = item.get("auction") or ("IAAI" if lot_id.startswith("0-") else "Copart")
        url = (detail or {}).get("url") or item.get("url") or f"https://bid.cars/en/lot/{lot_id}"
        hp = item.get("horsepower")

        decoded = decode_vin(vin, model_rules, horsepower=hp)
        if not decoded["valid"]:
            funnel["invalid_vin"] += 1
            continue

        year = item.get("year") or decoded.get("year_from_vin")
        mileage_k = normalize_mileage_k(
            (detail or {}).get("odometer_mi") if detail and detail.get("odometer_mi") is not None else item.get("odometer_mi"),
            item.get("mileage_k"),
            rounding=rounding,
        )
        if mileage_k is None:
            funnel["missing_mileage"] += 1
            continue

        # Phase-1 vehicle filter (year, mileage max, body, drive, engine, trim)
        veh_excl = check_search_vehicle_filters(decoded, search_cfg, year, mileage_k)
        if veh_excl:
            funnel[veh_excl] += 1
            continue

        # Merge loss, primary, secondary damage (detail > cached > listing)
        loss_type = (detail or {}).get("loss_type") or item.get("loss_type")
        primary_damage = (detail or {}).get("primary_damage") or item.get("damage")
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

        dmg_excl, dmg_reason = check_damage_exclusions(loss_type, primary_damage, secondary_damage, common_rules, search_cfg)
        if dmg_excl and dmg_reason:
            funnel[dmg_reason] += 1
            continue

        # Merge sale_doc & export_ok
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
        doc_class = classify_sale_doc(sale_doc, common_rules)

        # Merge seller + seller_approved (detail > listing if present > cached)
        raw_seller = (item.get("seller") or "").strip()
        raw_approved = item.get("seller_approved")
        used_cache_for_seller = False
        if detail and detail.get("seller") is not None:
            eff_seller = detail.get("seller")
            eff_approved = detail.get("seller_approved")
        elif raw_seller and raw_seller not in ("---", "N/A", "null") and raw_approved is not None:
            eff_seller = raw_seller
            eff_approved = raw_approved
        elif cached and cached.get("seller_status") in ("insurer", "likely_insurance", "non_insurer"):
            eff_seller = cached.get("seller")
            eff_approved = cached.get("seller_approved")
            used_cache_for_seller = True
        else:
            eff_seller = raw_seller
            eff_approved = raw_approved

        if used_cache_for_seller or (cached and cached.get("secondary_checked") and not detail):
            cached_hits += 1

        seller_eval = evaluate_seller(eff_seller, eff_approved, doc_class, common_rules)
        if seller_eval["decision"] == "exclude":
            funnel[seller_eval["exclude_reason"] or "seller_excluded"] += 1
            continue

        # Novelty check by lot_id AND VIN
        lot_known = known_lots.get(lot_id)
        vin_history = known_vins.get(vin, [])
        vin_closed = [h for h in vin_history if h.get("state") == "CLOSED" and h.get("lot_id") != lot_id]
        vin_active = [h for h in vin_history if h.get("state") in ("OPEN", "MERGED", "BRANCH") and h.get("lot_id") != lot_id]

        is_new_lot_id = lot_known is None
        is_rejected_lot = lot_known is not None and lot_known.get("state") == "CLOSED"
        is_relisted_rejected_vin = is_new_lot_id and bool(vin_closed)
        is_relisted_active_vin = is_new_lot_id and bool(vin_active)
        is_new_for_pr = is_new_lot_id and not is_relisted_rejected_vin and not is_relisted_active_vin

        if is_relisted_rejected_vin:
            skipped_rejected_vins.append(
                {
                    "lot_id": lot_id,
                    "vin": vin,
                    "previous_closed_lots": [h.get("lot_id") for h in vin_closed],
                    "previous_prs": [h.get("pr_number") for h in vin_closed if h.get("pr_number")],
                }
            )
        if is_relisted_active_vin:
            relisted_active_vins.append(
                {
                    "lot_id": lot_id,
                    "vin": vin,
                    "active_lots": [h.get("lot_id") for h in vin_active],
                    "active_prs": [h.get("pr_number") for h in vin_active if h.get("pr_number")],
                }
            )

        # Decide whether browser needs to open this lot detail page (policy A2: seller:--- OR all new lots)
        needs_reasons: list[str] = []
        if not is_rejected_lot and not is_relisted_rejected_vin:
            if seller_eval["decision"] == "needs_detail":
                needs_reasons.append("seller_missing_or_unverified")
            if is_new_for_pr and not secondary_checked:
                needs_reasons.append("new_lot_secondary_damage")

        if needs_reasons:
            detail_urls.append(
                {
                    "lot_id": lot_id,
                    "vin": vin,
                    "url": url,
                    "reasons": needs_reasons,
                }
            )

        if seller_eval["seller_status"] == "unverified" and not is_rejected_lot and not is_relisted_rejected_vin:
            unverified_sellers.append(lot_id)

        if decoded["unknown_vin"]:
            unknown_vin_codes.append({"lot_id": lot_id, "vin": vin, "code": decoded["code"], "title": item.get("title")})
        if decoded["vin_power_mismatch"]:
            vin_power_mismatches.append(
                {
                    "lot_id": lot_id,
                    "vin": vin,
                    "vin_engine": decoded["engine"],
                    "horsepower": hp,
                }
            )

        mileage_conf = compute_mileage_conf(mileage_k, search_cfg["mileage_confidence"])
        odometer_status = (detail or {}).get("odometer_status") or item.get("odometer_status") or (cached or {}).get("odometer_status")
        vehicle_status = (detail or {}).get("vehicle_status") or item.get("status") or "No information"
        sale_status = (detail or {}).get("sale_status") or item.get("sale_status") or "unknown"
        current_bid = (
            detail.get("current_bid_usd")
            if detail and detail.get("current_bid_usd") is not None
            else item.get("current_bid_usd")
        )
        buy_now = (
            detail.get("buy_now_usd")
            if detail and detail.get("buy_now_usd") is not None
            else item.get("buy_now_usd")
        )
        auction_start = (detail or {}).get("auction_start_gmt") or item.get("auction_start_gmt") or ""

        flags = list(seller_eval["flags"])
        if decoded["unknown_vin"]:
            flags.append("unknown_vin")
        if decoded["vin_power_mismatch"]:
            flags.append("vin_power_mismatch")
        if mileage_k == 0:
            flags.append("mileage_zero")
        if odometer_status and odometer_status.lower() in suspicious_odo:
            flags.append(f"odometer:{odometer_status}")
        if not secondary_checked:
            flags.append("secondary_unchecked")

        combined_damage = format_damage_combined(loss_type, primary_damage)
        for wkw in common_rules.get("warn_damage_keywords", []):
            if wkw.lower() in combined_damage.lower() or (secondary_damage and wkw.lower() in secondary_damage.lower()):
                flags.append(f"warn_damage:{wkw}")

        passing.append(
            {
                "lot_id": lot_id,
                "auction": auction,
                "year": int(year) if year is not None else "",
                "trim": decoded["formatted_trim"],
                "vin": vin,
                "mileage_k": mileage_k,
                "mileage_conf": mileage_conf,
                "seller": seller_eval["seller_normalized"],
                "seller_status": seller_eval["seller_status"],
                "sale_doc": sale_doc,
                "export_ok": "yes" if export_ok_bool is True else ("no" if export_ok_bool is False else "unknown"),
                "location": (item.get("location") or "").strip(),
                "damage": combined_damage,
                "status": vehicle_status,
                "est_min_usd": "" if item.get("est_min_usd") is None else int(item["est_min_usd"]),
                "est_max_usd": "" if item.get("est_max_usd") is None else int(item["est_max_usd"]),
                "auction_start_gmt": auction_start,
                "current_bid_usd": 0 if current_bid is None else int(current_bid),
                "buy_now_usd": "" if buy_now is None else int(buy_now),
                "url": url,
                "secondary_damage": "" if secondary_damage is None else str(secondary_damage).strip(),
                "sale_status": sale_status,
                # Extra metadata (not written as CSV columns, used for card/PR/diff/cache)
                "_meta": {
                    "is_new_for_pr": is_new_for_pr,
                    "is_relisted_rejected_vin": is_relisted_rejected_vin,
                    "is_relisted_active_vin": is_relisted_active_vin,
                    "secondary_checked": secondary_checked,
                    "airbags": (detail or {}).get("airbags") or (cached or {}).get("airbags"),
                    "keys": (detail or {}).get("keys") or (cached or {}).get("keys"),
                    "odometer_status": odometer_status,
                    "flags": flags,
                    "vin_warnings": decoded["warnings"],
                    "doc_class": doc_class,
                    "seller_approved": eff_approved,
                },
            }
        )

    return {
        "total_raw": len(dedup_raw),
        "passed_count": len(passing),
        "excluded_by_reason": dict(sorted(funnel.items())),
        "cached_hits": cached_hits,
        "detail_urls": detail_urls,
        "passing": passing,
        "relisted_rejected_vins": skipped_rejected_vins,
        "relisted_active_vins": relisted_active_vins,
        "unknown_vin_codes": unknown_vin_codes,
        "vin_power_mismatches": vin_power_mismatches,
        "unverified_sellers": unverified_sellers,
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
            # Avoid false diff when legacy snapshot lacks trailing columns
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


# ---------------------------------------------------------------------------
# Card & PR rendering from canonical templates
# ---------------------------------------------------------------------------

def _fmt_usd(val: Any) -> str:
    if val is None or val == "":
        return "—"
    return f"${int(val):,}"


def render_lot_card(
    repo_root: Path,
    lot: dict[str, Any],
    search_id: str,
    model_rules: dict[str, Any],
    common_rules: dict[str, Any],
    snapshot_rel: str,
    first_seen: str,
) -> str:
    tpl = (repo_root / "templates" / "lot_card.md").read_text(encoding="utf-8")
    meta = lot.get("_meta") or {}
    flags = set(meta.get("flags") or [])

    damage_table = str(lot["damage"]).replace("|", r"\|")
    est_min, est_max = lot.get("est_min_usd"), lot.get("est_max_usd")
    if est_min != "" and est_max != "":
        est_display = f"{_fmt_usd(est_min)} – {_fmt_usd(est_max)}"
    else:
        est_display = "—"
    auction_start_display = f"{lot['auction_start_gmt']} GMT" if lot.get("auction_start_gmt") else "TBD"

    # Build ## Повреждения section if detail-level info was collected
    dmg_lines: list[str] = []
    if meta.get("secondary_checked"):
        sec_val = lot.get("secondary_damage") or "Не указано"
        dmg_lines.append(f"- Основное: {lot['damage']}")
        dmg_lines.append(f"- Вторичное (bid.cars, Vehicle information): {sec_val}")
        if meta.get("airbags"):
            dmg_lines.append(f"- Подушки (Airbags): {meta['airbags']}")
        if meta.get("keys"):
            dmg_lines.append(f"- Ключи (Keys): {meta['keys']}")
    damages_body = ("\n" + "\n".join(dmg_lines) + "\n") if dmg_lines else "\n"

    # Build ## Открытые вопросы strictly from rule facts
    questions: list[str] = []
    if lot["seller_status"] == "likely_insurance":
        questions.append(
            "- Продавец «No information» с голубой галочкой (страница лота), документ salvage-типа: "
            "`seller: likely_insurance` (rules/common.md, разд. 1–2)."
        )
    elif lot["seller_status"] == "unverified":
        questions.append(
            "- Продавец не подтверждён (`seller_status: unverified`). Проверить поле Seller на странице лота (rules/common.md, разд. 1)."
        )

    if int(lot["mileage_conf"]) < 100:
        questions.append(
            f"- Уверенность по пробегу {lot['mileage_conf']}% ({lot['mileage_k']}k mi, rules/common.md, разд. 4)."
        )
    if "mileage_zero" in flags:
        questions.append("- Пробег указан как `0k mi` — проверить достоверность одометра.")
    if meta.get("odometer_status") and any(f.startswith("odometer:") for f in flags):
        questions.append(f"- Статус одометра: `{meta['odometer_status']}` — проверить фактический пробег.")

    non_running = [s.lower() for s in common_rules.get("non_running_statuses", ["Stationary", "Starts", "No information"])]
    veh_status_low = str(lot.get("status", "")).lower()
    if any(nr in veh_status_low for nr in non_running) or "key missing" in veh_status_low:
        questions.append(f"- Состояние на аукционе: {lot['status']}.")

    if any(f.startswith("warn_damage:") for f in flags):
        questions.append(f"- Множественные повреждения (`{lot['damage']}`).")

    if "unknown_vin" in flags:
        questions.append("- Неизвестный или низкоуверенный код VIN (`trim: unknown`): проверить комплектацию и пополнить `rules/*.yaml`.")
    if "vin_power_mismatch" in flags:
        for w in meta.get("vin_warnings") or []:
            if "Конфликт VIN" in w:
                questions.append(f"- {w}")

    if "doc_parts_only" in flags:
        questions.append(f"- Документ `{lot['sale_doc']}` — `doc: parts_only` (rules/common.md, разд. 2).")
    elif "check_doc" in flags:
        questions.append(f"- Чистый титул (`{lot['sale_doc']}`) при страховом продавце: `flag: check_doc` (rules/common.md, разд. 2).")
    elif "doc_unverified" in flags:
        questions.append(f"- Документ `{lot['sale_doc']}` расшифрован неуверенно — `doc: unverified` (rules/common.md, разд. 2).")

    if "secondary_unchecked" in flags:
        questions.append("- Вторичное повреждение не проверено (rules/common.md, разд. 3).")

    open_questions_body = ("\n" + "\n".join(questions) + "\n") if questions else "\n"

    return tpl.format(
        lot_id=lot["lot_id"],
        search=search_id,
        auction=lot["auction"],
        vin=lot["vin"],
        year=lot["year"],
        trim=lot["trim"],
        mileage_k=lot["mileage_k"],
        mileage_conf=lot["mileage_conf"],
        seller=lot["seller"],
        seller_status=lot["seller_status"],
        sale_doc=lot["sale_doc"],
        export_ok=lot["export_ok"],
        url=lot["url"],
        first_seen=first_seen,
        make=model_rules.get("make", ""),
        model=model_rules.get("model", ""),
        snapshot_path=snapshot_rel,
        location=lot["location"],
        damage_table=damage_table,
        vehicle_status=lot["status"],
        est_display=est_display,
        current_bid_display=_fmt_usd(lot.get("current_bid_usd", 0)),
        buy_now_display=_fmt_usd(lot.get("buy_now_usd")),
        auction_start_display=auction_start_display,
        damages_body=damages_body,
        open_questions_body=open_questions_body,
    )


def render_lot_pr(
    repo_root: Path,
    lot: dict[str, Any],
    snapshot_rel: str,
    observed_at: str,
    common_rules: dict[str, Any],
) -> str:
    tpl = (repo_root / "templates" / "lot_pr.md").read_text(encoding="utf-8")
    short_url = f"https://bid.cars/en/lot/{lot['lot_id']}"
    auction_start_gmt = lot.get("auction_start_gmt") or ""
    auction_start_display = f"{auction_start_gmt} GMT" if auction_start_gmt else "TBD"
    seller_pr = (
        lot["seller_status"]
        if lot["seller_status"] in ("likely_insurance", "unverified")
        else lot["seller"]
    )

    started = False
    active_ended = set(common_rules.get("active_or_ended_sale_statuses", ["live", "sold", "on_approval", "ended", "archived"]))
    if lot.get("sale_status") in active_ended:
        started = True
    elif auction_start_gmt and observed_at:
        try:
            obs_dt = datetime.fromisoformat(observed_at.replace("Z", "+00:00"))
            start_dt = datetime.strptime(auction_start_gmt, "%Y-%m-%d %H:%M").replace(tzinfo=timezone.utc)
            if start_dt <= obs_dt:
                started = True
        except ValueError:
            pass

    started_warning = (
        f"\n> ⚠️ **Внимание:** торги по лоту уже начались или завершились (статус: `{lot.get('sale_status', 'unknown')}`, время: {auction_start_display}).\n"
        if started
        else ""
    )

    return tpl.format(
        snapshot_path=snapshot_rel,
        started_warning=started_warning,
        lot_id=lot["lot_id"],
        short_url=short_url,
        year=lot["year"],
        trim=lot["trim"],
        mileage_k=lot["mileage_k"],
        mileage_conf=lot["mileage_conf"],
        seller_pr_display=seller_pr,
        auction_start_display=auction_start_display,
    )


# ---------------------------------------------------------------------------
# Subcommand implementations
# ---------------------------------------------------------------------------

def cmd_plan(args: argparse.Namespace) -> int:
    repo_root = Path(args.repo_root).resolve()
    common_rules, search_cfg, model_rules = load_configs(repo_root, args.search)
    raw = load_raw_search_input(Path(args.raw))

    code, err = validate_raw_search(raw)
    if code != EXIT_OK:
        out = {"status": raw.get("status", "error"), "exit_code": code, "reason": err, "layout_warnings": raw.get("layout_warnings", [])}
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return code

    cache = load_lot_facts_cache(repo_root / "state" / "lot_facts.json")
    known_index = load_known_index(repo_root, offline=args.offline, known_index_path=Path(args.known_index) if args.known_index else None)
    ev = evaluate_lots(raw, common_rules, search_cfg, model_rules, cache, known_index)

    plan = {
        "status": "ok",
        "search": args.search,
        "observed_at": raw.get("observed_at"),
        "source_mode": raw.get("source_mode", "json"),
        "calibrated": bool(raw.get("calibrated", False)),
        "total_raw": ev["total_raw"],
        "candidates_count": ev["passed_count"],
        "cached_hits": ev["cached_hits"],
        "excluded_by_reason": ev["excluded_by_reason"],
        "detail_urls_count": len(ev["detail_urls"]),
        "detail_urls": ev["detail_urls"],
        "relisted_rejected_vins": ev["relisted_rejected_vins"],
        "relisted_active_vins": ev["relisted_active_vins"],
        "unknown_vin_codes": ev["unknown_vin_codes"],
        "vin_power_mismatches": ev["vin_power_mismatches"],
    }
    payload = json.dumps(plan, ensure_ascii=False, indent=2) + "\n"
    if args.out:
        Path(args.out).write_text(payload, encoding="utf-8")
    print(payload, end="")
    return EXIT_OK


def cmd_build(args: argparse.Namespace) -> int:
    repo_root = Path(args.repo_root).resolve()
    common_rules, search_cfg, model_rules = load_configs(repo_root, args.search)
    raw = load_raw_search_input(Path(args.raw))

    code, err = validate_raw_search(raw)
    if code != EXIT_OK:
        out = {"status": raw.get("status", "error"), "exit_code": code, "reason": err}
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return code

    details_map: dict[str, dict[str, Any]] = {}
    if args.details:
        det_raw = load_raw_details_input(Path(args.details))
        for entry in det_raw.get("lots") or []:
            if entry.get("status") == "blocked":
                out = {"status": "blocked", "exit_code": EXIT_BLOCKED, "reason": entry.get("reason") or "Blocked on lot detail page"}
                print(json.dumps(out, ensure_ascii=False, indent=2))
                return EXIT_BLOCKED
            if entry.get("lot_id"):
                details_map[str(entry["lot_id"])] = entry

    cache_path = repo_root / "state" / "lot_facts.json"
    cache = load_lot_facts_cache(cache_path)
    known_index = load_known_index(repo_root, offline=args.offline, known_index_path=Path(args.known_index) if args.known_index else None)

    ev = evaluate_lots(raw, common_rules, search_cfg, model_rules, cache, known_index, details_map=details_map)

    # Update cache with newly confirmed detail-page facts (NEVER cache unverified sellers!)
    cache_updated = False
    if args.update_cache:
        cache_lots = cache.setdefault("lots", {})
        for lot in ev["passing"]:
            lid = lot["lot_id"]
            meta = lot["_meta"]
            if lot["seller_status"] in ("insurer", "likely_insurance") or meta["secondary_checked"]:
                existing = cache_lots.get(lid, {})
                updated_entry = {
                    "vin": lot["vin"],
                    "seller": lot["seller"] if lot["seller_status"] != "unverified" else existing.get("seller"),
                    "seller_approved": meta.get("seller_approved") if lot["seller_status"] != "unverified" else existing.get("seller_approved"),
                    "seller_status": lot["seller_status"] if lot["seller_status"] != "unverified" else existing.get("seller_status"),
                    "sale_doc": lot["sale_doc"] or existing.get("sale_doc"),
                    "export_ok": (lot["export_ok"] == "yes") if lot["export_ok"] in ("yes", "no") else existing.get("export_ok"),
                    "secondary_damage": lot["secondary_damage"] if meta["secondary_checked"] else existing.get("secondary_damage"),
                    "secondary_checked": bool(meta["secondary_checked"] or existing.get("secondary_checked")),
                    "airbags": meta.get("airbags") or existing.get("airbags"),
                    "keys": meta.get("keys") or existing.get("keys"),
                    "odometer_status": meta.get("odometer_status") or existing.get("odometer_status"),
                    "checked_at": raw.get("observed_at") or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                }
                if updated_entry != existing:
                    cache_lots[lid] = updated_entry
                    cache_updated = True
        # Also record explicitly excluded detail-page sellers/secondary damages so they aren't re-fetched
        passing_ids = {lot["lot_id"] for lot in ev["passing"]}
        for lid, det in details_map.items():
            if det.get("status") != "ok" or lid in passing_ids:
                continue
            if det.get("seller") is not None or det.get("secondary_damage") is not None:
                existing = cache_lots.get(lid, {})
                det_doc_class = classify_sale_doc(det.get("sale_doc") or existing.get("sale_doc"), common_rules)
                det_seller_eval = evaluate_seller(det.get("seller"), det.get("seller_approved"), det_doc_class, common_rules)
                updated_excl = {
                    "vin": (det.get("vin") or existing.get("vin") or "").upper() or None,
                    "seller": det.get("seller") if det.get("seller") is not None else existing.get("seller"),
                    "seller_approved": det.get("seller_approved") if det.get("seller_approved") is not None else existing.get("seller_approved"),
                    "seller_status": det_seller_eval["seller_status"] if det.get("seller") is not None else existing.get("seller_status"),
                    "sale_doc": det.get("sale_doc") or existing.get("sale_doc"),
                    "export_ok": det.get("export_ok") if det.get("export_ok") is not None else existing.get("export_ok"),
                    "secondary_damage": det.get("secondary_damage") if det.get("secondary_damage") is not None else existing.get("secondary_damage"),
                    "secondary_checked": bool(det.get("secondary_damage") is not None or existing.get("secondary_checked")),
                    "checked_at": det.get("observed_at") or raw.get("observed_at"),
                }
                if updated_excl != existing:
                    cache_lots[lid] = updated_excl
                    cache_updated = True
        if cache_updated:
            save_lot_facts_cache(cache_path, cache)

    # Snapshot diff vs previous snapshot
    prev_path = latest_snapshot_path(repo_root, args.search)
    prev_rows = load_snapshot_csv(prev_path) if prev_path else []
    diff = compute_snapshot_diff(prev_rows, ev["passing"])

    # Determine snapshot timestamp & CSV content
    ts_str = args.timestamp
    if not ts_str:
        obs = raw.get("observed_at")
        if obs:
            dt = datetime.fromisoformat(obs.replace("Z", "+00:00")).astimezone(timezone.utc)
        else:
            dt = datetime.now(timezone.utc)
        ts_str = dt.strftime("%Y-%m-%dT%H%MZ")

    csv_columns = list(common_rules.get("csv_columns") or LEGACY_CSV_COLUMNS)
    snap_rel = f"snapshots/{args.search}/{ts_str}.csv"
    snap_path = repo_root / snap_rel

    import io
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=csv_columns, extrasaction="ignore", lineterminator="\n")
    writer.writeheader()
    for row in ev["passing"]:
        writer.writerow(row)
    csv_text = buf.getvalue()

    snapshot_written = False
    snapshot_skipped_unchanged = False
    if args.write_snapshot:
        if args.skip_unchanged and prev_path is not None:
            prev_text = prev_path.read_text(encoding="utf-8").replace("\r\n", "\n")
            if prev_text == csv_text:
                snapshot_skipped_unchanged = True
                snap_rel = str(prev_path.relative_to(repo_root))
        if not snapshot_skipped_unchanged:
            snap_path.parent.mkdir(parents=True, exist_ok=True)
            snap_path.write_text(csv_text, encoding="utf-8", newline="\n")
            snapshot_written = True

    new_for_pr = [lot for lot in ev["passing"] if lot["_meta"]["is_new_for_pr"]]

    report = {
        "schema_version": 1,
        "status": "ok",
        "search": args.search,
        "observed_at": raw.get("observed_at") or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "timestamp": ts_str,
        "snapshot_path": snap_rel,
        "snapshot_written": snapshot_written,
        "snapshot_skipped_unchanged": snapshot_skipped_unchanged,
        "previous_snapshot": str(prev_path.relative_to(repo_root)) if prev_path else None,
        "cache_updated": cache_updated,
        "total_raw": ev["total_raw"],
        "passed_count": ev["passed_count"],
        "excluded_by_reason": ev["excluded_by_reason"],
        "cached_hits": ev["cached_hits"],
        "unverified_sellers": ev["unverified_sellers"],
        "unknown_vin_codes": ev["unknown_vin_codes"],
        "vin_power_mismatches": ev["vin_power_mismatches"],
        "relisted_rejected_vins": ev["relisted_rejected_vins"],
        "relisted_active_vins": ev["relisted_active_vins"],
        "diff": diff,
        "new_for_pr_count": len(new_for_pr),
        "new_for_pr": new_for_pr,
    }

    payload = json.dumps(report, ensure_ascii=False, indent=2) + "\n"
    if args.out:
        Path(args.out).write_text(payload, encoding="utf-8")
    print(payload, end="")
    return EXIT_OK


def _open_pr_with_fallback(
    repo_root: Path,
    head: str,
    title: str,
    body: str,
    label: str,
) -> str:
    proc = subprocess.run(
        [
            "gh",
            "pr",
            "create",
            "--base",
            "main",
            "--head",
            head,
            "--title",
            title,
            "--body",
            body,
            "--label",
            label,
        ],
        cwd=str(repo_root),
        text=True,
        capture_output=True,
    )
    if proc.returncode == 0:
        return proc.stdout.strip()

    # Fallback to REST API if GraphQL write returns HTTP 403
    if "403" in (proc.stderr or "") or "GraphQL" in (proc.stderr or ""):
        remote_url = run_cmd(["git", "remote", "get-url", "origin"], repo_root).stdout.strip()
        m = re.search(r"github\.com[:/]([^/]+)/([^/.]+)", remote_url)
        if not m:
            raise RuntimeError(f"gh pr create failed ({proc.stderr}) and could not parse origin URL {remote_url}")
        owner, repo = m.group(1), m.group(2)
        api_out = run_cmd(
            [
                "gh",
                "api",
                "-X",
                "POST",
                f"repos/{owner}/{repo}/pulls",
                "-f",
                f"title={title}",
                "-f",
                f"body={body}",
                "-f",
                f"head={head}",
                "-f",
                "base=main",
            ],
            repo_root,
        ).stdout
        pr_data = json.loads(api_out)
        pr_num = pr_data["number"]
        run_cmd(
            [
                "gh",
                "api",
                "-X",
                "POST",
                f"repos/{owner}/{repo}/issues/{pr_num}/labels",
                "-f",
                f"labels[]={label}",
            ],
            repo_root,
        )
        return str(pr_data.get("html_url", f"#{pr_num}"))

    raise RuntimeError(f"gh pr create failed for {head}: {proc.stderr.strip()}")


def cmd_publish(args: argparse.Namespace) -> int:
    repo_root = Path(args.repo_root).resolve()
    report = json.loads(Path(args.report).read_text(encoding="utf-8"))
    if report.get("status") != "ok":
        print(f"[error] Report status is not ok: {report.get('status')}", file=sys.stderr)
        return EXIT_ERROR

    search_id = report["search"]
    common_rules, _search_cfg, model_rules = load_configs(repo_root, search_id)
    display_model = str(model_rules.get("display_model") or model_rules.get("model") or "")
    snap_rel = report["snapshot_path"]
    ts_str = report["timestamp"]
    # Human readable time in commit subject: YYYY-MM-DDTHH:MMZ
    ts_human = re.sub(r"T(\d{2})(\d{2})Z$", r"T\1:\2Z", ts_str)

    results: dict[str, Any] = {
        "search": search_id,
        "dry_run": bool(args.dry_run),
        "snapshot_committed": False,
        "prs_created": [],
        "prs_skipped_existing": [],
    }

    if not args.dry_run:
        # AGENTS.md: always fetch & rebase main before committing; never force push
        run_cmd(["git", "fetch", "origin"], repo_root)
        cur_branch = run_cmd(["git", "rev-parse", "--abbrev-ref", "HEAD"], repo_root).stdout.strip()
        if cur_branch != "main":
            run_cmd(["git", "checkout", "main"], repo_root)
        run_cmd(["git", "rebase", "origin/main"], repo_root)

    # 1. Commit snapshot & updated cache directly to main (AGENTS.md)
    if not args.no_snapshot_commit and (report.get("snapshot_written") or report.get("cache_updated")):
        files_to_stage: list[str] = []
        if report.get("snapshot_written") and (repo_root / snap_rel).exists():
            files_to_stage.append(snap_rel)
        if report.get("cache_updated") and (repo_root / "state" / "lot_facts.json").exists():
            files_to_stage.append("state/lot_facts.json")

        funnel_parts = ", ".join(f"{k}={v}" for k, v in (report.get("excluded_by_reason") or {}).items()) or "none"
        commit_subject = f"Snapshot {search_id} {ts_human}: {report['passed_count']} lots"
        commit_body = (
            f"All: {report['total_raw']} -> passed: {report['passed_count']}\n"
            f"Excluded: {funnel_parts}\n"
            f"New for PR: {report['new_for_pr_count']}, Disappeared: {len(report['diff']['disappeared_lots'])}, "
            f"Changed: {len(report['diff']['changed_lots'])}"
        )
        if args.dry_run:
            results["snapshot_commit_preview"] = {"files": files_to_stage, "subject": commit_subject, "body": commit_body}
        elif files_to_stage:
            run_cmd(["git", "add", "--", *files_to_stage], repo_root)
            staged = run_cmd(["git", "diff", "--cached", "--name-only"], repo_root).stdout.strip()
            if staged:
                run_cmd(["git", "commit", "-m", commit_subject, "-m", commit_body], repo_root)
                run_cmd(["git", "push", "origin", "main"], repo_root)
                results["snapshot_committed"] = True

    # 2. Idempotently create branches & PRs for each new lot
    if not args.no_prs:
        known = load_known_index(repo_root, offline=args.dry_run)
        known_lots = known.get("lots") or {}
        for lot in report.get("new_for_pr") or []:
            lid = lot["lot_id"]
            branch = f"lot/{lid}"
            if lid in known_lots:
                results["prs_skipped_existing"].append({"lot_id": lid, "reason": f"already known ({known_lots[lid]['state']})"})
                continue

            label = "iaai" if lid.startswith("0-") else "copart"
            pr_title = f"Lot {lid}: {lot['year']} {display_model} {lot['trim']}, {lot['mileage_k']}k mi"
            card_rel = f"registry/{search_id}/{lid}.md"
            card_md = render_lot_card(repo_root, lot, search_id, model_rules, common_rules, snap_rel, ts_str)
            pr_body = render_lot_pr(repo_root, lot, snap_rel, report["observed_at"], common_rules)

            if args.dry_run:
                results["prs_created"].append({"lot_id": lid, "branch": branch, "label": label, "title": pr_title, "file": card_rel})
                continue

            # Check remote branch right before worktree creation (extra safety for concurrent runs)
            ls_rem = run_cmd(["git", "ls-remote", "--heads", "origin", branch], repo_root).stdout.strip()
            if ls_rem:
                results["prs_skipped_existing"].append({"lot_id": lid, "reason": "remote branch exists"})
                continue

            with tempfile.TemporaryDirectory(prefix=f"auctioneer-{lid}-") as tmpdir:
                wt_path = Path(tmpdir) / "wt"
                run_cmd(["git", "worktree", "add", "-b", branch, str(wt_path), "main"], repo_root)
                try:
                    target = wt_path / card_rel
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_text(card_md, encoding="utf-8", newline="\n")
                    run_cmd(["git", "add", card_rel], wt_path)
                    run_cmd(["git", "commit", "-m", f"Lot {lid}: {lot['year']} {display_model} {lot['trim']}"], wt_path)
                    run_cmd(["git", "push", "-u", "origin", branch], wt_path)
                finally:
                    run_cmd(["git", "worktree", "remove", "--force", str(wt_path)], repo_root, check=False)
                    run_cmd(["git", "branch", "-D", branch], repo_root, check=False)

            pr_url = _open_pr_with_fallback(repo_root, branch, pr_title, pr_body, label)
            results["prs_created"].append({"lot_id": lid, "branch": branch, "label": label, "title": pr_title, "url": pr_url})

    print(json.dumps(results, ensure_ascii=False, indent=2))
    return EXIT_OK


def cmd_init_cache(args: argparse.Namespace) -> int:
    repo_root = Path(args.repo_root).resolve()
    cache_path = Path(args.out) if args.out else (repo_root / "state" / "lot_facts.json")
    cache = load_lot_facts_cache(cache_path)
    lots = cache.setdefault("lots", {})

    # Read all snapshots in chronological order; keep only confirmed sellers (never cache `unverified`)
    snap_root = repo_root / "snapshots"
    added = 0
    if snap_root.exists():
        for csv_path in sorted(snap_root.glob("*/*.csv")):
            ts_name = csv_path.stem
            with csv_path.open("r", encoding="utf-8", newline="") as f:
                for row in csv.DictReader(f):
                    lid = (row.get("lot_id") or "").strip()
                    s_status = (row.get("seller_status") or "").strip()
                    if not lid or s_status not in ("insurer", "likely_insurance"):
                        continue
                    vin = (row.get("vin") or "").strip().upper()
                    existing = lots.get(lid, {})
                    sec_dmg = (row.get("secondary_damage") or "").strip() or existing.get("secondary_damage")
                    lots[lid] = {
                        "vin": vin or existing.get("vin"),
                        "seller": row.get("seller", "").strip(),
                        "seller_approved": True,
                        "seller_status": s_status,
                        "sale_doc": row.get("sale_doc", "").strip(),
                        "export_ok": True if row.get("export_ok") == "yes" else (False if row.get("export_ok") == "no" else None),
                        "secondary_damage": sec_dmg,
                        "secondary_checked": bool(existing.get("secondary_checked") or bool(row.get("secondary_damage"))),
                        "checked_at": ts_name,
                    }
                    added += 1

    # Check if any lot/* branches already have confirmed seller updates (e.g. from HISTORY.md runs)
    try:
        refs = run_cmd(
            ["git", "for-each-ref", "--format=%(refname:short)", "refs/remotes/origin/lot/"],
            repo_root,
        ).stdout.splitlines()
        for ref in refs:
            lid = ref.split("lot/", 1)[-1]
            files = run_cmd(["git", "ls-tree", "-r", "--name-only", ref], repo_root).stdout.splitlines()
            reg = [f for f in files if f.startswith("registry/") and f.endswith(".md")]
            if not reg:
                continue
            content = run_cmd(["git", "show", f"{ref}:{reg[0]}"], repo_root).stdout
            fm_m = CARD_FRONTMATTER_RE.match(content)
            if not fm_m:
                continue
            fm = load_yaml_text(fm_m.group(1))
            s_status = str(fm.get("seller_status") or "")
            if s_status in ("insurer", "likely_insurance") and lid not in lots:
                lots[lid] = {
                    "vin": str(fm.get("vin") or "").upper(),
                    "seller": str(fm.get("seller") or ""),
                    "seller_approved": True,
                    "seller_status": s_status,
                    "sale_doc": str(fm.get("sale_doc") or ""),
                    "export_ok": True if fm.get("export_ok") == "yes" else (False if fm.get("export_ok") == "no" else None),
                    "secondary_damage": None,
                    "secondary_checked": False,
                    "checked_at": str(fm.get("first_seen") or ""),
                }
                added += 1
    except subprocess.CalledProcessError:
        pass

    save_lot_facts_cache(cache_path, cache)
    print(json.dumps({"status": "ok", "cache_path": str(cache_path), "cached_lots": len(lots), "processed_records": added}, ensure_ascii=False, indent=2))
    return EXIT_OK


def cmd_audit(args: argparse.Namespace) -> int:
    repo_root = Path(args.repo_root).resolve()
    errors: list[str] = []
    warnings: list[str] = []

    # 1. Validate rules/common.yaml and all searches/*.yaml + linked model rules
    common_path = repo_root / "rules" / "common.yaml"
    if not common_path.exists():
        errors.append("Missing rules/common.yaml")
        common_rules: dict[str, Any] = {}
    else:
        common_rules = load_yaml_file(common_path)

    search_configs: dict[str, tuple[dict[str, Any], dict[str, Any]]] = {}
    for sp in sorted((repo_root / "searches").glob("*.yaml")):
        try:
            scfg = load_yaml_file(sp)
            sid = scfg["id"]
            mpath = resolve_model_rules_path(repo_root, str(scfg["model_rules"]))
            if not mpath.exists():
                errors.append(f"{sp.name}: missing model_rules {mpath}")
                continue
            mcfg = load_yaml_file(mpath)
            search_configs[sid] = (scfg, mcfg)
        except Exception as exc:
            errors.append(f"Failed loading {sp.name}: {exc}")

    # 2. Validate snapshots
    snap_root = repo_root / "snapshots"
    unverified_count = 0
    crlf_files: list[str] = []
    if snap_root.exists():
        for csv_path in sorted(snap_root.glob("*/*.csv")):
            sid = csv_path.parent.name
            raw_bytes = csv_path.read_bytes()
            if b"\r\n" in raw_bytes:
                crlf_files.append(str(csv_path.relative_to(repo_root)))
            rows = load_snapshot_csv(csv_path)
            lot_ids = [r.get("lot_id", "") for r in rows]
            if lot_ids != sorted(lot_ids):
                errors.append(f"{csv_path.relative_to(repo_root)}: rows not sorted by lot_id")
            if sid not in search_configs:
                warnings.append(f"{csv_path.relative_to(repo_root)}: unknown search id `{sid}`")
                continue
            scfg, mcfg = search_configs[sid]
            for idx, r in enumerate(rows, start=2):
                lid = r.get("lot_id", "")
                vin = (r.get("vin") or "").strip().upper()
                if not LOT_ID_RE.fullmatch(lid):
                    errors.append(f"{csv_path.name}:{idx}: invalid lot_id `{lid}`")
                if not VIN_RE.fullmatch(vin):
                    errors.append(f"{csv_path.name}:{idx}: invalid VIN `{vin}`")
                try:
                    mk = int(r["mileage_k"])
                    mc = int(r["mileage_conf"])
                    exp = compute_mileage_conf(mk, scfg["mileage_confidence"])
                    if mc != exp:
                        errors.append(f"{csv_path.name}:{idx} ({lid}): mileage_conf={mc}, expected {exp}")
                except Exception:
                    errors.append(f"{csv_path.name}:{idx} ({lid}): invalid mileage fields")
                if r.get("seller_status") == "unverified":
                    unverified_count += 1
                excl, reason = check_damage_exclusions(None, r.get("damage"), r.get("secondary_damage"), common_rules, scfg)
                if excl:
                    errors.append(f"{csv_path.name}:{idx} ({lid}): excluded damage leaked into snapshot ({reason})")

    if crlf_files:
        warnings.append(f"{len(crlf_files)} legacy snapshot CSV files use CRLF line endings (new snapshots use LF).")
    if unverified_count:
        warnings.append(f"{unverified_count} snapshot rows have `seller_status: unverified` (will be verified on next live run).")

    # 3. Validate PRs & lot/* branches when online
    open_sold_prs: list[int] = []
    duplicate_open_vins: dict[str, list[int]] = {}
    if not args.offline:
        try:
            proc = run_cmd(
                ["gh", "pr", "list", "--state", "open", "--limit", "500", "--json", "number,title,headRefName,labels,files"],
                repo_root,
            )
            prs = json.loads(proc.stdout or "[]")
            lot_to_vin = _snapshot_lot_vin_map(repo_root)
            vin_to_prs: dict[str, list[int]] = defaultdict(list)
            for pr in prs:
                num = pr["number"]
                head = pr.get("headRefName") or ""
                labels = {lb["name"] for lb in (pr.get("labels") or [])}
                files = [f["path"] for f in (pr.get("files") or [])]
                if not head.startswith("lot/"):
                    errors.append(f"Open PR #{num} violates AGENTS.md: non-lot branch `{head}`")
                    continue
                lid = head[len("lot/") :]
                expected_label = "iaai" if lid.startswith("0-") else "copart"
                if expected_label not in labels:
                    errors.append(f"Open PR #{num} ({lid}): missing expected label `{expected_label}`")
                if len(files) != 1 or not files[0].startswith("registry/") or not files[0].endswith(f"/{lid}.md"):
                    errors.append(f"Open PR #{num} ({lid}): expected single file registry/<search>/{lid}.md, got {files}")
                if "sold" in labels:
                    open_sold_prs.append(num)
                vin = lot_to_vin.get(lid)
                if vin:
                    vin_to_prs[vin].append(num)
            duplicate_open_vins = {v: nums for v, nums in vin_to_prs.items() if len(nums) > 1}
            for vin, nums in duplicate_open_vins.items():
                errors.append(f"Duplicate VIN `{vin}` across open PRs: {nums}")
        except (subprocess.CalledProcessError, FileNotFoundError) as exc:
            warnings.append(f"Online PR audit skipped (gh error: {exc})")

    if open_sold_prs:
        warnings.append(f"Open PRs with `sold` label awaiting owner close: {open_sold_prs}")

    summary = {
        "status": "ok" if not errors else "failed",
        "searches_validated": sorted(search_configs.keys()),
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

    sp_plan = sub.add_parser("plan", help="Validate raw search JSON and emit minimal detail_urls to open.")
    sp_plan.add_argument("--search", required=True, help="Search id (matches searches/<id>.yaml)")
    sp_plan.add_argument("--raw", required=True, help="Path to raw_search.json from tools/bidcars_extract.js")
    sp_plan.add_argument("--out", help="Optional output path for plan JSON")
    sp_plan.add_argument("--offline", action="store_true", help="Do not call gh CLI")
    sp_plan.add_argument("--known-index", help="Optional JSON file overriding known PR/branch/VIN index")
    sp_plan.set_defaults(func=cmd_plan)

    sp_build = sub.add_parser("build", help="Merge details, filter, build LF CSV snapshot, diff, and update cache.")
    sp_build.add_argument("--search", required=True, help="Search id")
    sp_build.add_argument("--raw", required=True, help="Path to raw_search.json")
    sp_build.add_argument("--details", help="Optional path to raw_lot_details.json")
    sp_build.add_argument("--timestamp", help="UTC snapshot timestamp YYYY-MM-DDTHHMMZ (defaults to observed_at)")
    sp_build.add_argument("--write-snapshot", action="store_true", help="Write CSV snapshot into snapshots/<search>/")
    sp_build.add_argument("--skip-unchanged", action="store_true", help="Skip writing snapshot if identical to latest CSV")
    sp_build.add_argument("--update-cache", action="store_true", help="Persist newly verified lot facts to state/lot_facts.json")
    sp_build.add_argument("--out", help="Output path for build_report.json")
    sp_build.add_argument("--offline", action="store_true", help="Do not call gh CLI")
    sp_build.add_argument("--known-index", help="Optional JSON file overriding known PR/branch/VIN index")
    sp_build.set_defaults(func=cmd_build)

    sp_pub = sub.add_parser("publish", help="Idempotently commit snapshot+cache to main and open PRs for new lots.")
    sp_pub.add_argument("--report", required=True, help="Path to build_report.json from `build`")
    sp_pub.add_argument("--dry-run", action="store_true", help="Preview git/PR actions without modifying git or GitHub")
    sp_pub.add_argument("--no-snapshot-commit", action="store_true", help="Skip committing snapshot/cache to main")
    sp_pub.add_argument("--no-prs", action="store_true", help="Skip opening PRs")
    sp_pub.set_defaults(func=cmd_publish)

    sp_init = sub.add_parser("init-cache", help="Bootstrap state/lot_facts.json from existing snapshots and lot/* branches.")
    sp_init.add_argument("--out", help="Output path (defaults to state/lot_facts.json)")
    sp_init.set_defaults(func=cmd_init_cache)

    sp_aud = sub.add_parser("audit", help="Audit rules, searches, snapshots, and open PRs.")
    sp_aud.add_argument("--offline", action="store_true", help="Skip GitHub API checks")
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
