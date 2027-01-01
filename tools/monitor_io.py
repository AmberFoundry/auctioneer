#!/usr/bin/env python3
"""Raw input loaders, field parsers, and structural validators for `MONITOR` (`tools/monitor.py`).

DAG invariant: depends ONLY on Python stdlib and pure `tools/domain_rules.py`
(no imports of `monitor`, `registry`, `vin_validator`, `subprocess`, or other tools).
"""

from __future__ import annotations

import csv
import json
import re
import sys
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import domain_rules  # noqa: E402

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_INCOMPLETE = 2
EXIT_BLOCKED = 3
EXIT_LAYOUT = 4
EXIT_AUDIT_FAIL = 5

RAW_SEARCH_ALLOWED_COLUMNS: set[str] = {
    # Колонки TSV из MONITOR.md (Шаг 1)
    "lot_id", "vin", "year", "hp", "mileage",
    "seller", "seller_approved", "sale_doc", "export_ok",
    "location", "damage", "status", "est",
    "auction_start", "bid", "buy_now", "sale_status", "url",
    # Канонические поля и алиасы из schemas/raw_search.schema.json / _normalize_raw_lot_record
    "auction", "title", "horsepower",
    "odometer_mi", "mileage_k", "odometer_status",
    "loss_type", "primary_damage", "secondary_damage",
    "vehicle_status", "est_min_usd", "est_max_usd",
    "auction_start_gmt", "auction_start_raw",
    "current_bid_usd", "buy_now_usd",
    "airbags", "keys",
}

DETAIL_ALLOWED_COLUMNS: set[str] = {
    "lot_id", "vin", "row_status", "vehicle_status", "reason", "url", "observed_at",
    "seller", "seller_approved", "sale_doc", "export_ok", "location",
    "loss_type", "primary_damage", "secondary_damage",
    "odometer", "odometer_mi", "mileage", "mileage_k", "odometer_status",
    "airbags", "keys",
    "current_bid_usd", "bid", "buy_now_usd", "buy_now",
    "sale_status", "auction_start", "auction_start_gmt",
}

DETAIL_PAYLOAD_COLUMNS: set[str] = {
    "seller", "seller_approved", "sale_doc", "export_ok", "location",
    "loss_type", "primary_damage", "secondary_damage",
    "odometer", "odometer_mi", "mileage", "mileage_k", "odometer_status",
    "vehicle_status", "airbags", "keys",
    "current_bid_usd", "bid", "buy_now_usd", "buy_now",
    "sale_status", "auction_start", "auction_start_gmt",
}

DETAIL_ROW_STATUSES: set[str] = {"ok", "blocked", "not_found", "layout_error"}

SNAPSHOT_TIMESTAMP_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{4}Z$")

_ODO_STATUS_RE = re.compile(
    r"\b(Not Actual|Actual|Exempt|Exceeds Mechanical Limits|Unknown)\b",
    re.I,
)
_PAREN_KM_RE = re.compile(r"\([^)]*(?:\b|(?<=\d))(?:km|kilometers?)\b[^)]*\)", re.I)
_EXPLICIT_MI_RE = re.compile(r"(?<!\d)(?<!\d\.)(\d{1,3}(?:[,\s]\d{3})+|\d+)\s*mi(?:les)?\b", re.I)
_EXPLICIT_K_MI_RE = re.compile(
    r"(?<!\d)(?<!\d\.)(\d+(?:\.\d+)?)\s*k(?:\s*mi(?:les)?\b|\b(?!\s*(?:km|kilometers?)\b))",
    re.I,
)
_PURE_KM_RE = re.compile(r"(?:\b|(?<=\d))(?:km|kilometers?)\b", re.I)
_BARE_MILEAGE_NUM_RE = re.compile(r"(?<!\d)(\d{1,3}(?:[,\s]\d{3})+|\d+(?:\.\d+)?)(?!\d)")

_MONTH_MAP = {
    "jan": 1, "january": 1,
    "feb": 2, "february": 2,
    "mar": 3, "march": 3,
    "apr": 4, "april": 4,
    "may": 5,
    "jun": 6, "june": 6,
    "jul": 7, "july": 7,
    "aug": 8, "august": 8,
    "sep": 9, "sept": 9, "september": 9,
    "oct": 10, "october": 10,
    "nov": 11, "november": 11,
    "dec": 12, "december": 12,
}

_WEEKDAY_PREFIX_RE = re.compile(
    r"^(?:Mon(?:day)?|Tue(?:sday)?|Wed(?:nesday)?|Thu(?:rsday)?|Fri(?:day)?|Sat(?:urday)?|Sun(?:day)?),?\s+",
    re.I,
)
_DMY_DATE_RE = re.compile(
    r"^(\d{1,2})\s+([A-Za-z]+)(?:\s+(\d{4}))?,?\s+(\d{1,2}):(\d{2})(?::\d{2})?(?:\s*(AM|PM))?$",
    re.I,
)
_MDY_DATE_RE = re.compile(
    r"^([A-Za-z]+)\s+(\d{1,2})(?:,?\s+(\d{4}))?,?\s+(\d{1,2}):(\d{2})(?::\d{2})?(?:\s*(AM|PM))?$",
    re.I,
)
_TZ_ABBR_OFFSETS_MIN: dict[str, int] = {
    "GMT": 0, "UTC": 0, "Z": 0,
    "EST": -5 * 60, "EDT": -4 * 60,
    "CST": -6 * 60, "CDT": -5 * 60,
    "MST": -7 * 60, "MDT": -6 * 60,
    "PST": -8 * 60, "PDT": -7 * 60,
    "AKST": -9 * 60, "AKDT": -8 * 60,
    "HST": -10 * 60,
    "CET": 1 * 60, "CEST": 2 * 60,
    "EET": 2 * 60, "EEST": 3 * 60,
    "GET": 4 * 60,
}
_ISO_START_RE = re.compile(
    r"^(\d{4}-\d{2}-\d{2})[ T](\d{1,2}):(\d{2})(?::(\d{2})(?:\.\d+)?)?"
    r"(?:\s*(AM|PM))?"
    r"(?:\s*(?:"
    r"(Z)"
    r"|(?:GMT|UTC)(?:\s*([+-])(?:(\d{2})(\d{2})|(\d{1,2})(?::(\d{2}))?))?"
    r"|([+-])(\d{2}):?(\d{2})"
    r"|(EST|EDT|CST|CDT|MST|MDT|PST|PDT|AKST|AKDT|HST|CET|CEST|EET|EEST|GET)"
    r"))?$",
    re.I,
)
_TRAILING_GMT_TZ_RE = re.compile(
    r"(?:^|\s)(?:GMT|UTC)(?:\s*([+-])(?:(\d{2})(\d{2})|(\d{1,2})(?::(\d{2}))?))?\s*$",
    re.I,
)
_TRAILING_ISO_OFFSET_RE = re.compile(
    r"(?:^|\s)([+-])(\d{2}):?(\d{2})\s*$",
)
_TRAILING_ABBR_TZ_RE = re.compile(
    r"(?:^|\s)(EST|EDT|CST|CDT|MST|MDT|PST|PDT|AKST|AKDT|HST|CET|CEST|EET|EEST|GET)\s*$",
    re.I,
)
_CANONICAL_SALE_STATUSES = {"upcoming", "live", "sold", "on_approval", "ended", "archived", "unknown"}
_ISO_TS_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:?\d{2})?$"
)
_DASH_ONLY_RE = re.compile(r"^[-—]+$")


# ---------------------------------------------------------------------------
# Scalar, mileage, timestamp, and sale-status parsers
# ---------------------------------------------------------------------------

def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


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
        return None if val < 0 else int(round(val))
    s = str(val).strip()
    if not s or s.lower() in ("-", "—", "n/a", "null", "none"):
        return None
    if re.search(r"-\s*\$?\s*\d", s):
        return None
    cleaned = re.sub(r"\.\d+\b", "", s)
    m = re.search(r"(\d{1,3}(?:[,\s\u00a0]\d{3})+|\d+)", cleaned)
    if not m:
        return None
    digits = re.sub(r"[,\s\u00a0]+", "", m.group(1))
    return int(digits) if digits else None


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
    s = str(val).strip()
    parts = re.split(r"\s*[-–—]\s*|\s+to\s+", s, maxsplit=1, flags=re.I)
    if len(parts) == 2:
        lo = _parse_usd_int(parts[0])
        hi = _parse_usd_int(parts[1])
        if lo is not None and hi is not None:
            return lo, hi
    cleaned = re.sub(r"\.\d+\b", "", s)
    nums = re.findall(r"(\d{1,3}(?:[,\s\u00a0]\d{3})+|\d+)", cleaned)
    if len(nums) >= 2:
        return int(re.sub(r"[,\s\u00a0]+", "", nums[0])), int(re.sub(r"[,\s\u00a0]+", "", nums[1]))
    return None, None


def _parse_mileage_str(val: Any) -> tuple[int | None, float | None, str | None]:
    if val is None or val == "" or isinstance(val, bool):
        return None, None, None
    if isinstance(val, (int, float)):
        if val >= 1000:
            return int(round(val)), None, None
        return None, float(val), None
    s = str(val).strip()
    if not s or s in ("-", "—", "N/A") or s.upper() == "N/A":
        return None, None, None

    odo_status: str | None = None
    sm = _ODO_STATUS_RE.search(s)
    if sm:
        odo_status = sm.group(1)

    cleaned = _PAREN_KM_RE.sub(" ", s)

    # Step A: explicit miles (priority over `k`, supports space & NBSP thousands separators)
    mm = _EXPLICIT_MI_RE.search(cleaned)
    if mm:
        num = int(re.sub(r"[,\s]+", "", mm.group(1)))
        return num, None, odo_status

    # Step B: explicit thousands of miles (`k`), guarding against `k km` / `k kilometers`
    km = _EXPLICIT_K_MI_RE.search(cleaned)
    if km:
        return None, float(km.group(1)), odo_status

    # Step C: guard against pure kilometers (never treat km as miles)
    if _PURE_KM_RE.search(cleaned):
        return None, None, odo_status

    # Step D: fallback for unitless numbers (TSV compatibility & de1042a)
    nm = _BARE_MILEAGE_NUM_RE.search(cleaned)
    if nm:
        raw_num = nm.group(1)
        has_thousands_sep = bool(re.search(r"[,\s]", raw_num))
        num_val = float(re.sub(r"[,\s]+", "", raw_num))
        if has_thousands_sep or num_val >= 1000 or odo_status is not None:
            return int(round(num_val)), None, odo_status
        return None, num_val, odo_status

    return None, None, odo_status


def _parse_offset_minutes(sign_ch: str, raw_h: str, raw_m: str | None) -> int | None:
    hrs = int(raw_h)
    mins = int(raw_m) if raw_m else 0
    if hrs > 14 or mins >= 60:
        return None
    sign = -1 if sign_ch == "-" else 1
    return sign * (hrs * 60 + mins)


def _apply_ampm(hour: int, ampm: str | None) -> int | None:
    if not ampm:
        return hour if 0 <= hour <= 23 else None
    if not (1 <= hour <= 12):
        return None
    ap = ampm.upper()
    if ap == "AM":
        return 0 if hour == 12 else hour
    if ap == "PM":
        return hour if hour == 12 else hour + 12
    return None


def _extract_trailing_tz_minutes(s: str) -> tuple[int, str] | None:
    gm = _TRAILING_GMT_TZ_RE.search(s)
    if gm:
        if gm.group(1):
            raw_h = gm.group(2) if gm.group(2) is not None else gm.group(4)
            raw_m = gm.group(3) if gm.group(2) is not None else gm.group(5)
            offset_min = _parse_offset_minutes(gm.group(1), str(raw_h), raw_m)
            if offset_min is None:
                return None
        else:
            offset_min = 0
        cleaned = s[: gm.start()].strip().rstrip(",")
        return offset_min, cleaned
    im = _TRAILING_ISO_OFFSET_RE.search(s)
    if im:
        offset_min = _parse_offset_minutes(im.group(1), im.group(2), im.group(3))
        if offset_min is None:
            return None
        cleaned = s[: im.start()].strip().rstrip(",")
        return offset_min, cleaned
    am = _TRAILING_ABBR_TZ_RE.search(s)
    if am:
        abbr = am.group(1).upper()
        offset_min = _TZ_ABBR_OFFSETS_MIN[abbr]
        cleaned = s[: am.start()].strip().rstrip(",")
        return offset_min, cleaned
    return None


def _parse_iso_ref_dt(raw_iso: Any) -> datetime | None:
    if not raw_iso:
        return None
    try:
        return datetime.fromisoformat(str(raw_iso).strip().replace("Z", "+00:00")).astimezone(timezone.utc)
    except ValueError:
        return None


def _resolve_omitted_year(
    month: int,
    day: int,
    hour: int,
    minute: int,
    offset_minutes: int,
    ref_dt: datetime | None,
) -> datetime | None:
    ref = ref_dt or datetime.now(timezone.utc)
    half_year_sec = 180 * 24 * 3600
    for yr in (ref.year, ref.year + 1, ref.year - 1):
        try:
            dt = datetime(yr, month, day, hour, minute, tzinfo=timezone.utc) - timedelta(minutes=offset_minutes)
        except ValueError:
            continue
        delta = (dt - ref).total_seconds()
        if yr == ref.year:
            if delta < -half_year_sec:
                try:
                    return datetime(ref.year + 1, month, day, hour, minute, tzinfo=timezone.utc) - timedelta(minutes=offset_minutes)
                except ValueError:
                    return dt
            if delta > half_year_sec:
                try:
                    return datetime(ref.year - 1, month, day, hour, minute, tzinfo=timezone.utc) - timedelta(minutes=offset_minutes)
                except ValueError:
                    return dt
            return dt
        return dt
    return None


def normalize_auction_start_gmt(raw: Any, *, ref_dt: datetime | None = None) -> str | None:
    if not raw:
        return None
    s = str(raw).strip()
    if not s or s.upper() in ("TBD", "N/A", "-", "—"):
        return None
    m = _ISO_START_RE.match(s)
    if m:
        hour = _apply_ampm(int(m.group(2)), m.group(5))
        minute = int(m.group(3))
        if hour is None or not (0 <= minute <= 59):
            return None
        try:
            dt = datetime.strptime(m.group(1), "%Y-%m-%d").replace(hour=hour, minute=minute, tzinfo=timezone.utc)
        except ValueError:
            return None
        offset_min = 0
        if m.group(7):
            raw_h = m.group(8) if m.group(8) is not None else m.group(10)
            raw_m = m.group(9) if m.group(8) is not None else m.group(11)
            parsed_off = _parse_offset_minutes(m.group(7), str(raw_h), raw_m)
            if parsed_off is None:
                return None
            offset_min = parsed_off
        elif m.group(12):
            parsed_off = _parse_offset_minutes(m.group(12), m.group(13), m.group(14))
            if parsed_off is None:
                return None
            offset_min = parsed_off
        elif m.group(15):
            offset_min = _TZ_ABBR_OFFSETS_MIN[m.group(15).upper()]
        if offset_min:
            dt = dt - timedelta(minutes=offset_min)
        return dt.strftime("%Y-%m-%d %H:%M")

    tz_extracted = _extract_trailing_tz_minutes(s)
    if tz_extracted is not None:
        offset_min, cleaned = tz_extracted
        cleaned = _WEEKDAY_PREFIX_RE.sub("", cleaned).strip()
        for rx, is_dmy in ((_DMY_DATE_RE, True), (_MDY_DATE_RE, False)):
            dm = rx.match(cleaned)
            if not dm:
                continue
            mon = _MONTH_MAP.get(dm.group(2 if is_dmy else 1).lower())
            day = int(dm.group(1 if is_dmy else 2))
            hour = _apply_ampm(int(dm.group(4)), dm.group(6))
            minute = int(dm.group(5))
            if mon is None or hour is None or not (0 <= minute <= 59):
                continue
            if dm.group(3):
                try:
                    dt = datetime(int(dm.group(3)), mon, day, hour, minute, tzinfo=timezone.utc) - timedelta(minutes=offset_min)
                    return dt.strftime("%Y-%m-%d %H:%M")
                except ValueError:
                    return None
            dt = _resolve_omitted_year(mon, day, hour, minute, offset_min, ref_dt)
            if dt is not None:
                return dt.strftime("%Y-%m-%d %H:%M")
    return None


def normalize_sale_status(raw: Any) -> str | None:
    if raw is None:
        return None
    s = str(raw).strip()
    if not s:
        return None
    low = s.lower()
    if low in _CANONICAL_SALE_STATUSES:
        return low
    if re.search(r"\bon[\s_]+approval\b|\bif\s+bid\b", low):
        return "on_approval"
    if re.search(r"\bnot\s+sold\b|\bended\b|\bfinished\b", low):
        return "ended"
    if re.search(r"\barchived\b", low):
        return "archived"
    if re.search(r"\bsold\b", low):
        return "sold"
    if re.search(r"\blive\b|\bjoin\s+live\b", low):
        return "live"
    if re.search(r"\bopened\s+auction\b|\bpre-?bid\b|\bupcoming\b|\btimed\s+auction\b|\bfuture(?:\s+sale)?\b|\bbuy\s+now\b", low):
        return "upcoming"
    return "unknown"


def _normalize_raw_lot_record(rec: dict[str, Any], *, ref_dt: datetime | None = None) -> dict[str, Any]:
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

    raw_start = out.get("auction_start_gmt") or out.get("auction_start") or out.get("auction_start_raw")
    if raw_start:
        raw_start_s = str(raw_start).strip()
        parsed_start = normalize_auction_start_gmt(raw_start_s, ref_dt=ref_dt)
        out["auction_start_gmt"] = parsed_start
        if parsed_start is None and raw_start_s and raw_start_s.upper() not in ("TBD", "N/A", "-", "—"):
            out["_unparsed_auction_start"] = raw_start_s

    if "sale_status" in out:
        out["sale_status"] = normalize_sale_status(out.get("sale_status"))

    for fld in (
        "secondary_damage",
        "loss_type",
        "primary_damage",
        "airbags",
        "keys",
        "odometer_status",
        "sale_status",
        "url",
        "vehicle_status",
        "seller",
        "sale_doc",
        "location",
    ):
        if fld in out and isinstance(out[fld], str) and out[fld].strip() == "":
            out[fld] = None

    return out


# ---------------------------------------------------------------------------
# Flexible raw input loaders (TSV or JSON)
# ---------------------------------------------------------------------------

def _parse_tsv_with_meta_detailed(text: str) -> tuple[dict[str, str], list[dict[str, str]], dict[str, Any]]:
    meta: dict[str, str] = {}
    data_lines: list[str] = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith("#"):
            for m in re.finditer(r'(\w+)=(?:"([^"]*)"|\'([^\']*)\'|([^\s#]+))', stripped[1:]):
                val = m.group(2) if m.group(2) is not None else (m.group(3) if m.group(3) is not None else m.group(4))
                meta[m.group(1)] = val
            continue
        data_lines.append(line)
    if not data_lines:
        return meta, [], {"extra_column_rows": []}
    reader = csv.DictReader(data_lines, delimiter="\t")
    rows: list[dict[str, str]] = []
    extra_column_rows: list[int] = []
    for row_idx, row in enumerate(reader, start=2):
        cleaned: dict[str, str] = {}
        has_extra = False
        for k, v in row.items():
            if k is None:
                has_extra = True
                continue
            key = str(k).strip()
            if isinstance(v, list):
                has_extra = True
                val = "\t".join(str(x or "") for x in v).strip()
            else:
                val = (v or "").strip()
            cleaned[key] = val
        if has_extra:
            extra_column_rows.append(row_idx)
        rows.append(cleaned)
    return meta, rows, {"extra_column_rows": extra_column_rows}


def _parse_tsv_with_meta(text: str) -> tuple[dict[str, str], list[dict[str, str]]]:
    meta, rows, _ = _parse_tsv_with_meta_detailed(text)
    return meta, rows


def _extract_tsv_header_columns(text: str) -> list[str]:
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        return [c.strip() for c in next(csv.reader([line], delimiter="\t"))]
    return []


def _normalize_control_status(val: Any) -> Any:
    if isinstance(val, str):
        return val.strip().lower()
    return val


def is_valid_iso_timestamp(val: Any) -> bool:
    if not isinstance(val, str):
        return False
    s = val.strip()
    if not s or not _ISO_TS_RE.fullmatch(s):
        return False
    try:
        datetime.fromisoformat(s.replace("Z", "+00:00"))
        return True
    except ValueError:
        return False


def _parse_nonneg_int_meta(meta: dict[str, str], key: str) -> tuple[int | None, str | None]:
    raw_v = meta.get(key)
    if raw_v is None or raw_v == "":
        return None, None
    try:
        iv = int(raw_v)
    except ValueError:
        return None, f"Некорректное целое значение в метаданных TSV `#{key}={raw_v!r}`."
    if iv < 0:
        return None, f"Отрицательное значение в метаданных TSV `#{key}={raw_v!r}`."
    return iv, None


def _tsv_layout_error_payload(reason: str) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "status": "layout_error",
        "reason": reason,
        "source_mode": "tsv",
        "layout_warnings": [reason],
        "lots": [],
    }


def _json_layout_error_payload(reason: str) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "status": "layout_error",
        "reason": reason,
        "source_mode": "json",
        "layout_warnings": [reason],
        "lots": [],
    }


def load_raw_search_input(path: Path) -> Any:
    text = path.read_text(encoding="utf-8-sig")
    stripped = text.lstrip()
    is_tsv = (
        path.suffix.lower() == ".tsv"
        or (path.suffix.lower() != ".json" and not stripped.startswith("{") and not stripped.startswith("["))
    )
    if is_tsv:
        meta, rows, tsv_meta = _parse_tsv_with_meta_detailed(text)
        tsv_columns = _extract_tsv_header_columns(text)
        ctrl_status = _normalize_control_status(meta.get("status", "ok"))
        counter_after_val: int | None = None
        counter_before_val: int | None = None
        if ctrl_status == "ok":
            counter_key = (
                "counter_after" if meta.get("counter_after") is not None
                else ("all" if meta.get("all") is not None else ("count" if meta.get("count") is not None else None))
            )
            if counter_key is not None:
                counter_after_val, err = _parse_nonneg_int_meta(meta, counter_key)
                if err:
                    return _tsv_layout_error_payload(err)
            if meta.get("counter_before") is not None:
                counter_before_val, err = _parse_nonneg_int_meta(meta, "counter_before")
                if err:
                    return _tsv_layout_error_payload(err)
            else:
                counter_before_val = counter_after_val
        obs_at = meta["observed_at"] if "observed_at" in meta else _utc_now_iso()
        ref_dt = _parse_iso_ref_dt(obs_at)
        return {
            "schema_version": 1,
            "status": ctrl_status,
            "reason": meta.get("reason"),
            "calibrated": False,
            "source_mode": "tsv",
            "tsv_columns": tsv_columns,
            "tsv_extra_column_rows": tsv_meta["extra_column_rows"],
            "layout_warnings": [],
            "search_url": meta.get("search_url", ""),
            "observed_at": obs_at,
            "counter_before": counter_before_val,
            "counter_after": counter_after_val,
            "lots": [_normalize_raw_lot_record(r, ref_dt=ref_dt) for r in rows],
        }

    if not stripped:
        return _json_layout_error_payload(f"Пустой JSON-файл --raw: {path.name}")
    try:
        raw = json.loads(text)
    except json.JSONDecodeError as exc:
        return _json_layout_error_payload(f"Некорректный JSON в --raw ({path.name}): {exc}")
    if isinstance(raw, dict):
        if "status" in raw:
            raw["status"] = _normalize_control_status(raw["status"])
        if isinstance(raw.get("lots"), list):
            ref_dt = _parse_iso_ref_dt(raw.get("observed_at"))
            raw["lots"] = [_normalize_raw_lot_record(r, ref_dt=ref_dt) if isinstance(r, dict) else r for r in raw["lots"]]
    return raw


def _normalize_detail_damage_placeholders(rec: dict[str, Any]) -> None:
    sec = rec.get("secondary_damage")
    if isinstance(sec, str) and _DASH_ONLY_RE.fullmatch(sec.strip()):
        rec["secondary_damage"] = "None"
    loss = rec.get("loss_type")
    if isinstance(loss, str):
        ls = loss.strip()
        if _DASH_ONLY_RE.fullmatch(ls) or ls.lower() in ("none", "n/a"):
            rec["loss_type"] = None


def _apply_detail_odometer_field(rec: dict[str, Any]) -> None:
    if rec.get("odometer") not in (None, ""):
        omi, mk, ost = _parse_mileage_str(rec.get("odometer"))
        if omi is not None and rec.get("odometer_mi") is None:
            rec["odometer_mi"] = omi
        if mk is not None and rec.get("mileage_k") is None:
            rec["mileage_k"] = mk
        if ost and not rec.get("odometer_status"):
            rec["odometer_status"] = ost


def load_raw_details_input(path: Path) -> Any:
    text = path.read_text(encoding="utf-8-sig")
    stripped = text.lstrip()
    is_tsv = (
        path.suffix.lower() == ".tsv"
        or (path.suffix.lower() != ".json" and not stripped.startswith("{") and not stripped.startswith("["))
    )
    if is_tsv:
        meta, rows, tsv_meta = _parse_tsv_with_meta_detailed(text)
        tsv_columns = _extract_tsv_header_columns(text)
        obs_at = meta.get("observed_at") or _utc_now_iso()
        ref_dt = _parse_iso_ref_dt(obs_at)
        lots = []
        for r in rows:
            norm = _normalize_raw_lot_record(r, ref_dt=ref_dt)
            _normalize_detail_damage_placeholders(norm)
            raw_row_st = norm.pop("row_status", None)
            if isinstance(raw_row_st, str):
                raw_row_st = raw_row_st.strip()
            norm["status"] = "ok" if not raw_row_st else str(raw_row_st).strip().lower()
            _apply_detail_odometer_field(norm)
            lots.append(norm)
        return {
            "schema_version": 1,
            "status": _normalize_control_status(meta.get("status", "ok")),
            "reason": meta.get("reason"),
            "source_mode": "tsv",
            "tsv_columns": tsv_columns,
            "tsv_extra_column_rows": tsv_meta["extra_column_rows"],
            "layout_warnings": [],
            "observed_at": obs_at,
            "lots": lots,
        }

    if not stripped:
        return _json_layout_error_payload(f"Пустой JSON-файл --details: {path.name}")
    try:
        det = json.loads(text)
    except json.JSONDecodeError as exc:
        return _json_layout_error_payload(f"Некорректный JSON в --details ({path.name}): {exc}")
    if isinstance(det, list):
        det = {
            "schema_version": 1,
            "status": "ok",
            "source_mode": "json",
            "layout_warnings": [],
            "observed_at": _utc_now_iso(),
            "lots": det,
        }
    elif isinstance(det, dict):
        det["source_mode"] = "json"
        det["status"] = _normalize_control_status(det.get("status", "ok"))
        raw_lw = det.get("layout_warnings")
        det["layout_warnings"] = list(raw_lw) if isinstance(raw_lw, list) else ([str(raw_lw)] if raw_lw else [])
    else:
        return det

    if isinstance(det.get("lots"), list):
        ref_dt = _parse_iso_ref_dt(det.get("observed_at"))
        norm_lots = []
        for r in det["lots"]:
            if not isinstance(r, dict):
                norm_lots.append(r)
                continue
            status_val = r.get("status")
            if status_val is None and r.get("row_status") is not None:
                status_val = r.get("row_status")
            nr = _normalize_raw_lot_record(r, ref_dt=ref_dt)
            _normalize_detail_damage_placeholders(nr)
            _apply_detail_odometer_field(nr)
            nr.pop("row_status", None)
            if status_val is not None:
                if isinstance(status_val, str) and status_val.strip().lower() in DETAIL_ROW_STATUSES:
                    nr["status"] = status_val.strip().lower()
                else:
                    nr["status"] = status_val
            norm_lots.append(nr)
        det["lots"] = norm_lots
    return det


# ---------------------------------------------------------------------------
# Structural validators & error formatting
# ---------------------------------------------------------------------------

def _validate_raw_tsv_structure(
    raw: dict[str, Any],
    lots: list[Any],
    counter_after: int | None,
    layout_warnings: list[str],
) -> tuple[int, str | None]:
    if "tsv_columns" in raw:
        raw_tsv_cols = list(raw.get("tsv_columns") or [])
        if raw_tsv_cols and any(not str(c).strip() for c in raw_tsv_cols):
            msg = (
                "TSV-заголовок содержит пустые имена колонок "
                "(проверьте двойные или висячие табуляции `\\t` в строке заголовка)."
            )
            layout_warnings.append(msg)
            raw["layout_warnings"] = layout_warnings
            return EXIT_LAYOUT, msg

        tsv_cols = [str(c).strip() for c in raw_tsv_cols if str(c).strip()]
        if tsv_cols or (counter_after is not None and int(counter_after) > 0) or lots:
            tsv_col_set = set(tsv_cols)
            unknown_cols = sorted(tsv_col_set - RAW_SEARCH_ALLOWED_COLUMNS)
            missing_cols: list[str] = [req for req in ("lot_id", "vin") if req not in tsv_col_set]
            if not (tsv_col_set & {"mileage", "odometer_mi", "mileage_k"}):
                missing_cols.append("mileage|odometer_mi|mileage_k")
            if missing_cols:
                msg = (
                    f"TSV-заголовок не содержит обязательных колонок ({', '.join(missing_cols)}); "
                    "проверьте разделитель Tab (`\\t`) и названия колонок."
                )
                layout_warnings.append(msg)
                if len(tsv_cols) > 1 and unknown_cols:
                    layout_warnings.append(
                        f"TSV-заголовок содержит неизвестные колонки: {', '.join(unknown_cols)}."
                    )
                raw["layout_warnings"] = layout_warnings
                return EXIT_LAYOUT, msg

            if unknown_cols:
                msg = f"TSV-заголовок содержит неизвестные колонки: {', '.join(unknown_cols)}."
                layout_warnings.append(msg)
                raw["layout_warnings"] = layout_warnings
                return EXIT_LAYOUT, msg

            dup_cols = sorted(c for c, cnt in Counter(tsv_cols).items() if cnt > 1)
            if dup_cols:
                msg = f"TSV-заголовок содержит дублирующиеся колонки: {', '.join(dup_cols)}."
                layout_warnings.append(msg)
                raw["layout_warnings"] = layout_warnings
                return EXIT_LAYOUT, msg

    extra_rows = raw.get("tsv_extra_column_rows")
    if extra_rows:
        rows_desc = ", ".join(str(x) for x in extra_rows) if isinstance(extra_rows, (list, tuple)) else str(extra_rows)
        prefix = "строки " if isinstance(extra_rows, (list, tuple)) else ""
        msg = (
            "В TSV обнаружены строки с лишними табуляциями "
            f"(выход за число колонок заголовка): {prefix}{rows_desc}."
        )
        if msg not in layout_warnings:
            layout_warnings.append(msg)
        raw["layout_warnings"] = layout_warnings
        return EXIT_LAYOUT, msg

    return EXIT_OK, None


def _validate_raw_lot_rows(
    raw: dict[str, Any],
    lots: list[Any],
    layout_warnings: list[str],
) -> tuple[int, str | None]:
    total_rows = len(lots)
    if total_rows == 0:
        return EXIT_OK, None
    if any(not isinstance(l, dict) for l in lots):
        msg = "Элементы поля `lots` должны быть объектами."
        layout_warnings.append(msg)
        raw["layout_warnings"] = layout_warnings
        return EXIT_LAYOUT, msg

    invalid_lot_ids = sum(
        1 for l in lots if not domain_rules.LOT_ID_RE.fullmatch(str(l.get("lot_id") or "").strip())
    )
    invalid_vins = sum(
        1 for l in lots if not domain_rules.VIN_RE.fullmatch(str(l.get("vin") or "").strip().upper())
    )
    missing_mileage = sum(
        1 for l in lots if l.get("odometer_mi") is None and l.get("mileage_k") is None
    )
    missing_sale_doc = sum(
        1 for l in lots if not str(l.get("sale_doc") or "").strip()
    )

    if invalid_lot_ids / total_rows > 0.4:
        msg = (
            f"У {invalid_lot_ids}/{total_rows} строк некорректный `lot_id` "
            "(возможно, сдвинуты колонки TSV или изменилась вёрстка)."
        )
        layout_warnings.append(msg)
        raw["layout_warnings"] = layout_warnings
        return EXIT_LAYOUT, msg

    if invalid_vins / total_rows > 0.4:
        msg = (
            f"У {invalid_vins}/{total_rows} строк отсутствует или некорректен `vin` "
            "(возможно, сдвинуты колонки TSV или изменилась вёрстка)."
        )
        layout_warnings.append(msg)
        raw["layout_warnings"] = layout_warnings
        return EXIT_LAYOUT, msg

    if total_rows >= 2 and (missing_mileage / total_rows > 0.5):
        msg = (
            f"У {missing_mileage}/{total_rows} строк не распознан пробег (`mileage`/`odometer_mi`/`mileage_k`) "
            "(возможно, сдвинуты колонки TSV или изменилась вёрстка)."
        )
        layout_warnings.append(msg)
        raw["layout_warnings"] = layout_warnings
        return EXIT_LAYOUT, msg

    if missing_sale_doc / total_rows > 0.5:
        layout_warnings.append(f"У {missing_sale_doc}/{total_rows} строк не извлечён `sale_doc`.")
        raw["layout_warnings"] = layout_warnings

    valid_lot_ids = [
        str(l.get("lot_id") or "").strip()
        for l in lots
        if domain_rules.LOT_ID_RE.fullmatch(str(l.get("lot_id") or "").strip())
    ]
    dup_lot_ids = sorted(lid for lid, cnt in Counter(valid_lot_ids).items() if cnt > 1)
    if dup_lot_ids:
        msg = f"В --raw обнаружены дубликаты `lot_id`: {', '.join(dup_lot_ids)}."
        layout_warnings.append(msg)
        raw["layout_warnings"] = layout_warnings
        return EXIT_LAYOUT, msg

    return EXIT_OK, None


def validate_raw_search(raw: dict[str, Any]) -> tuple[int, str | None]:
    if not isinstance(raw, dict):
        return EXIT_LAYOUT, "Сырой JSON выдачи должен быть объектом."
    raw_lw = raw.get("layout_warnings")
    layout_warnings: list[str] = list(raw_lw) if isinstance(raw_lw, list) else ([str(raw_lw)] if raw_lw else [])

    if "schema_version" in raw and raw["schema_version"] is not None:
        sv = raw["schema_version"]
        if isinstance(sv, bool) or sv != 1:
            msg = f"Неподдерживаемая `schema_version` в --raw: {sv!r} (ожидалось 1)."
            layout_warnings.append(msg)
            raw["layout_warnings"] = layout_warnings
            return EXIT_LAYOUT, msg

    status = raw.get("status")
    if status == "blocked":
        return EXIT_BLOCKED, raw.get("reason") or "Сайт заблокировал доступ / обнаружена капча."
    if status == "layout_error":
        reason = str(raw.get("reason") or "Ошибка разметки сайта (layout_error).")
        if reason not in layout_warnings:
            layout_warnings.append(reason)
        raw["layout_warnings"] = layout_warnings
        return EXIT_LAYOUT, reason
    if status == "incomplete":
        return EXIT_INCOMPLETE, raw.get("reason") or "Неполный сбор выдачи (All (N) не совпал)."
    if status != "ok":
        msg = f"Неожиданный статус сырой выдачи: {status!r}"
        layout_warnings.append(msg)
        raw["layout_warnings"] = layout_warnings
        return EXIT_LAYOUT, msg

    obs_at = raw.get("observed_at")
    if obs_at is not None and not is_valid_iso_timestamp(obs_at):
        msg = f"Некорректный формат `observed_at` в --raw: {obs_at!r} (ожидался ISO-8601 UTC)."
        layout_warnings.append(msg)
        raw["layout_warnings"] = layout_warnings
        return EXIT_LAYOUT, msg

    lots = raw.get("lots")
    if not isinstance(lots, list):
        msg = "Поле `lots` отсутствует или не является массивом."
        layout_warnings.append(msg)
        raw["layout_warnings"] = layout_warnings
        return EXIT_LAYOUT, msg

    is_tsv = raw.get("source_mode") == "tsv"
    counter_before = raw.get("counter_before")
    if counter_before is not None and (isinstance(counter_before, bool) or not isinstance(counter_before, int) or counter_before < 0):
        msg = f"Некорректное значение `counter_before` в --raw: {counter_before!r}."
        layout_warnings.append(msg)
        raw["layout_warnings"] = layout_warnings
        return EXIT_LAYOUT, msg

    counter_after = raw.get("counter_after")
    if counter_after is None:
        if is_tsv:
            return (
                EXIT_INCOMPLETE,
                "В TSV-выгрузке не указан заголовок `# all=<N>` (или `# counter_after=<N>`) со счётчиком All (N).",
            )
        return (
            EXIT_INCOMPLETE,
            "В JSON-выгрузке не указано поле `counter_after` со счётчиком All (N).",
        )
    if isinstance(counter_after, bool) or not isinstance(counter_after, int) or counter_after < 0:
        msg = f"Некорректное значение `counter_after` в --raw: {counter_after!r}."
        layout_warnings.append(msg)
        raw["layout_warnings"] = layout_warnings
        return EXIT_LAYOUT, msg

    if is_tsv:
        tsv_rc, tsv_err = _validate_raw_tsv_structure(raw, lots, counter_after, layout_warnings)
        if tsv_rc != EXIT_OK:
            return tsv_rc, tsv_err

    row_rc, row_err = _validate_raw_lot_rows(raw, lots, layout_warnings)
    if row_rc != EXIT_OK:
        return row_rc, row_err

    unique_ids = {
        str(l.get("lot_id")).strip()
        for l in lots
        if isinstance(l, dict) and domain_rules.LOT_ID_RE.fullmatch(str(l.get("lot_id") or "").strip())
    }
    if len(unique_ids) != int(counter_after):
        return (
            EXIT_INCOMPLETE,
            f"Неполный сбор: уникальных карточек {len(unique_ids)}, счётчик All ({counter_after}).",
        )
    return EXIT_OK, None


def _has_detail_payload(entry: dict[str, Any]) -> bool:
    for col in DETAIL_PAYLOAD_COLUMNS:
        val = entry.get(col)
        if val is None:
            continue
        if isinstance(val, str) and not val.strip():
            continue
        return True
    return False


def _validate_details_tsv_structure(
    det: dict[str, Any],
    layout_warnings: list[str],
) -> tuple[int, str | None]:
    raw_tsv_cols = list(det.get("tsv_columns") or [])
    if raw_tsv_cols and any(not str(c).strip() for c in raw_tsv_cols):
        msg = (
            "TSV-заголовок --details содержит пустые имена колонок "
            "(проверьте двойные или висячие табуляции `\\t` в строке заголовка)."
        )
        layout_warnings.append(msg)
        det["layout_warnings"] = layout_warnings
        return EXIT_LAYOUT, msg

    tsv_cols = [str(c).strip() for c in raw_tsv_cols if str(c).strip()]
    tsv_col_set = set(tsv_cols)
    unknown_cols = sorted(tsv_col_set - DETAIL_ALLOWED_COLUMNS)

    if not tsv_cols or "lot_id" not in tsv_col_set:
        msg = (
            "TSV-заголовок --details пуст или не содержит обязательной колонки `lot_id`; "
            "проверьте разделитель Tab (`\\t`) и названия колонок."
        )
        layout_warnings.append(msg)
        if len(tsv_cols) > 1 and unknown_cols:
            layout_warnings.append(
                f"TSV-заголовок --details содержит неизвестные колонки: {', '.join(unknown_cols)}."
            )
        det["layout_warnings"] = layout_warnings
        return EXIT_LAYOUT, msg

    if "status" in tsv_col_set:
        msg = (
            "Колонка `status` в TSV --details не поддерживается: используйте `row_status` для статуса сбора "
            "(ok|blocked|not_found|layout_error) и `vehicle_status` для состояния авто (Run and Drive / Stationary / ...)."
        )
        layout_warnings.append(msg)
        other_unknown = [c for c in unknown_cols if c != "status"]
        if other_unknown:
            layout_warnings.append(
                f"TSV-заголовок --details содержит неизвестные колонки: {', '.join(other_unknown)}."
            )
        det["layout_warnings"] = layout_warnings
        return EXIT_LAYOUT, msg

    if unknown_cols:
        msg = f"TSV-заголовок --details содержит неизвестные колонки: {', '.join(unknown_cols)}."
        layout_warnings.append(msg)
        det["layout_warnings"] = layout_warnings
        return EXIT_LAYOUT, msg

    if not (tsv_col_set & (DETAIL_PAYLOAD_COLUMNS | {"row_status"})):
        msg = (
            "TSV-заголовок --details не содержит ни одной содержательной колонки или `row_status`; "
            "проверьте разделитель Tab (`\\t`) и названия колонок."
        )
        layout_warnings.append(msg)
        det["layout_warnings"] = layout_warnings
        return EXIT_LAYOUT, msg

    dup_cols = sorted(c for c, cnt in Counter(tsv_cols).items() if cnt > 1)
    if dup_cols:
        msg = f"TSV-заголовок --details содержит дублирующиеся колонки: {', '.join(dup_cols)}."
        layout_warnings.append(msg)
        det["layout_warnings"] = layout_warnings
        return EXIT_LAYOUT, msg

    extra_rows = det.get("tsv_extra_column_rows")
    if extra_rows:
        rows_desc = ", ".join(str(x) for x in extra_rows) if isinstance(extra_rows, (list, tuple)) else str(extra_rows)
        prefix = "строки " if isinstance(extra_rows, (list, tuple)) else ""
        msg = (
            "В TSV --details обнаружены строки с лишними табуляциями "
            f"(выход за число колонок заголовка): {prefix}{rows_desc}."
        )
        layout_warnings.append(msg)
        det["layout_warnings"] = layout_warnings
        return EXIT_LAYOUT, msg

    return EXIT_OK, None


def _validate_details_rows(
    lots: list[Any],
    raw_vins_by_lot: dict[str, str] | None,
) -> tuple[int, str | None, list[str], set[str]]:
    for entry in lots:
        if isinstance(entry, dict) and entry.get("status") == "blocked":
            reason = str(entry.get("reason") or "Blocked on lot detail page")
            return EXIT_BLOCKED, reason, [], set()

    row_errors: list[str] = []
    seen_lot_ids: set[str] = set()
    for idx, entry in enumerate(lots, start=1):
        if not isinstance(entry, dict):
            row_errors.append(f"Строка #{idx} в --details не является объектом.")
            continue

        st = entry.get("status")
        lid = str(entry.get("lot_id") or "").strip()

        if st == "layout_error":
            reason = entry.get("reason") or f"Failed to parse detail page for lot `{lid or '?'}`"
            row_errors.append(f"{lid}: {reason}" if lid else str(reason))
            continue

        if st not in DETAIL_ROW_STATUSES:
            row_errors.append(
                f"Строка #{idx} ({lid or '?'}): недопустимый статус `{st}` "
                f"(ожидалось одно из: {', '.join(sorted(DETAIL_ROW_STATUSES))})."
            )

        if not domain_rules.LOT_ID_RE.fullmatch(lid):
            row_errors.append(
                f"Строка #{idx}: некорректный или отсутствующий `lot_id` `{lid}` "
                "(возможно, сдвинуты колонки TSV)."
            )
        elif lid in seen_lot_ids:
            row_errors.append(f"Строка #{idx}: дубликат `lot_id` `{lid}` в --details.")
        else:
            seen_lot_ids.add(lid)

        vin_val = str(entry.get("vin") or "").strip().upper()
        if vin_val and not domain_rules.VIN_RE.fullmatch(vin_val):
            row_errors.append(
                f"Строка #{idx} ({lid or '?'}): некорректный формат `vin` `{vin_val}` "
                "(возможно, сдвинуты колонки TSV)."
            )
        elif vin_val and raw_vins_by_lot and lid in raw_vins_by_lot:
            expected_vin = str(raw_vins_by_lot[lid] or "").strip().upper()
            if expected_vin and vin_val != expected_vin:
                row_errors.append(
                    f"Строка #{idx} ({lid}): несовпадение `vin` между --details (`{vin_val}`) и --raw (`{expected_vin}`)."
                )

        if st == "ok" and not _has_detail_payload(entry):
            row_errors.append(
                f"Строка #{idx} ({lid or '?'}): статус `ok`, но не заполнено ни одно содержательное поле."
            )

    if row_errors:
        return EXIT_LAYOUT, row_errors[0], row_errors, seen_lot_ids
    return EXIT_OK, None, [], seen_lot_ids


def validate_raw_details(
    det: Any,
    *,
    raw_lot_ids: set[str] | None = None,
    raw_vins_by_lot: dict[str, str] | None = None,
) -> tuple[int, str | None, list[str]]:
    if not isinstance(det, dict):
        msg = "Вход --details должен быть JSON-объектом, массивом или TSV."
        return EXIT_LAYOUT, msg, [msg]

    raw_lw = det.get("layout_warnings")
    layout_warnings: list[str] = list(raw_lw) if isinstance(raw_lw, list) else ([str(raw_lw)] if raw_lw else [])

    if "schema_version" in det and det["schema_version"] is not None:
        sv = det["schema_version"]
        if isinstance(sv, bool) or sv != 1:
            msg = f"Неподдерживаемая `schema_version` в --details: {sv!r} (ожидалось 1)."
            layout_warnings.append(msg)
            det["layout_warnings"] = layout_warnings
            return EXIT_LAYOUT, msg, layout_warnings

    status = det.get("status")
    if status == "blocked":
        reason = str(det.get("reason") or "Сайт заблокировал доступ на странице лота / обнаружена капча.")
        return EXIT_BLOCKED, reason, layout_warnings
    if status == "layout_error":
        reason = str(det.get("reason") or "Ошибка разметки страниц лотов (layout_error).")
        if reason not in layout_warnings:
            layout_warnings.append(reason)
        det["layout_warnings"] = layout_warnings
        return EXIT_LAYOUT, reason, layout_warnings
    if status == "incomplete":
        reason = str(det.get("reason") or "Неполный сбор страниц лотов (incomplete).")
        return EXIT_INCOMPLETE, reason, layout_warnings
    if status != "ok":
        msg = f"Неожиданный верхнеуровневый статус файла --details: {status!r}."
        layout_warnings.append(msg)
        det["layout_warnings"] = layout_warnings
        return EXIT_LAYOUT, msg, layout_warnings

    lots = det.get("lots")
    if not isinstance(lots, list):
        msg = "Поле `lots` в --details отсутствует или не является массивом."
        layout_warnings.append(msg)
        det["layout_warnings"] = layout_warnings
        return EXIT_LAYOUT, msg, layout_warnings

    if det.get("source_mode") == "tsv":
        tsv_rc, tsv_err = _validate_details_tsv_structure(det, layout_warnings)
        if tsv_rc != EXIT_OK:
            return tsv_rc, tsv_err, layout_warnings

    if len(lots) == 0:
        msg = "Файл --details не содержит ни одной строки лотов."
        layout_warnings.append(msg)
        det["layout_warnings"] = layout_warnings
        return EXIT_LAYOUT, msg, layout_warnings

    row_rc, row_err, row_errors, seen_lot_ids = _validate_details_rows(lots, raw_vins_by_lot)
    if row_rc != EXIT_OK:
        if row_errors:
            layout_warnings.extend(row_errors)
            det["layout_warnings"] = layout_warnings
        return row_rc, row_err, layout_warnings

    if raw_lot_ids and not (seen_lot_ids & raw_lot_ids):
        msg = "Ни один lot_id из --details не совпадает с --raw; возможно, передан файл от другого поиска."
        layout_warnings.append(msg)
        det["layout_warnings"] = layout_warnings
        return EXIT_LAYOUT, msg, layout_warnings

    return EXIT_OK, None, layout_warnings


def format_raw_validation_error(raw: Any, code: int, err: str | None) -> dict[str, Any]:
    raw_dict = raw if isinstance(raw, dict) else {}
    status_label = {
        EXIT_BLOCKED: "blocked",
        EXIT_INCOMPLETE: "incomplete",
        EXIT_LAYOUT: "layout_error",
    }.get(code, "error")
    raw_warnings = raw_dict.get("layout_warnings")
    if isinstance(raw_warnings, list):
        warnings = list(raw_warnings)
    elif raw_warnings:
        warnings = [str(raw_warnings)]
    else:
        warnings = []
    if code == EXIT_LAYOUT and not warnings and err:
        warnings = [err]
    return {
        "status": status_label,
        "exit_code": code,
        "reason": err,
        "layout_warnings": warnings,
    }


def validate_snapshot_timestamp(ts_str: str) -> str | None:
    if not SNAPSHOT_TIMESTAMP_RE.fullmatch(ts_str):
        return f"Invalid --timestamp `{ts_str}`: expected UTC format YYYY-MM-DDTHHMMZ."
    try:
        datetime.strptime(ts_str, "%Y-%m-%dT%H%MZ")
    except ValueError as exc:
        return f"Invalid calendar date in --timestamp `{ts_str}`: {exc}"
    return None


def validate_snapshot_rel_path(repo_root: Path, snap_rel: str, search_id: str) -> tuple[Path | None, str | None]:
    norm = str(snap_rel or "").strip().replace("\\", "/")
    if not norm:
        return None, None
    parts = norm.split("/")
    if (
        len(parts) != 3
        or parts[0] != "snapshots"
        or parts[1] != search_id
        or not parts[2].endswith(".csv")
        or any(p in ("", ".", "..") for p in parts)
    ):
        return None, f"Invalid snapshot_path `{snap_rel}` (expected `snapshots/{search_id}/<timestamp>.csv`)."
    root_res = repo_root.resolve()
    full_res = (root_res / norm).resolve()
    if not full_res.is_relative_to(root_res):
        return None, f"snapshot_path escapes repository root: `{snap_rel}`."
    return full_res, None


def validate_build_report(report: Any) -> str | None:
    if not isinstance(report, dict):
        return "Build report root must be a JSON object."
    if report.get("status") != "ok":
        return f"Report status is not ok: {report.get('status')!r}"
    sv = report.get("schema_version", 2)
    if isinstance(sv, bool) or sv not in (1, 2):
        return f"Unsupported build report schema_version: {sv!r} (expected 1 or 2)."
    if not isinstance(report.get("search"), str) or not str(report["search"]).strip():
        return "Build report missing valid `search` string."
    passing = report.get("passing")
    if passing is not None and not isinstance(passing, list):
        return "Build report field `passing` must be a list."
    return None
