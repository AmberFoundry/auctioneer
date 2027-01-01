#!/usr/bin/env python3
"""Deterministic auction history reconstruction & source-scoring CLI for AmberFoundry/auctioneer.

Subcommands:
  plan          Discover all non-rejected, non-final lots from registry/lots/ + registry/vehicles/, emit prioritized query plan.
  fetch-http    Fetch zero-browser HTTP SSR sources (e.g., Bid Rider) directly into raw JSON.
  build         Normalize raw JSON/TSV observations, apply guards & weights, dedup rounds, diff baseline.
  publish       Update registry/lots/ + registry/vehicles/ + state/source_metrics.json locally (use git_sync.py publish --zone core to commit/push).
  rank-sources  Print source leaderboard by field weights, empirical metrics, and env reachability.
  audit         Validate rules/history_sources.yaml and state/source_metrics.json integrity.

Exit codes:
  0  Success
  1  Configuration, argument, or runtime error
  5  Audit found policy or data errors
"""

from __future__ import annotations

import argparse
import csv
import html
import json
import re
import string
import sys
import urllib.error
import urllib.request
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT_DEFAULT = SCRIPT_DIR.parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from mini_yaml import load_yaml_file  # noqa: E402
import registry as reg  # noqa: E402

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_AUDIT_FAIL = 5

VIN_RE = re.compile(r"^[A-HJ-NPR-Z0-9]{17}$")
LOT_ID_RE = re.compile(r"^[01]-\d+$")
CARD_FRONTMATTER_RE = re.compile(r"^---\r?\n(.*?)\r?\n---", re.S)

UA_HTTP = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

TZ_OFFSETS_HOURS: dict[str, int] = {
    "GMT": 0,
    "UTC": 0,
    "Z": 0,
    "EST": -5,
    "EDT": -4,
    "CST": -6,
    "CDT": -5,
    "MST": -7,
    "MDT": -6,
    "PST": -8,
    "PDT": -7,
    "AKST": -9,
    "AKDT": -8,
    "HST": -10,
    "CET": 1,
    "CEST": 2,
    "EET": 2,
    "EEST": 3,
    "GET": 4,
}

MONTH_MAP: dict[str, int] = {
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

HISTORY_COMMENT_MARKER = "<!-- auctioneer-history-summary -->"
CARD_SUMMARY_START = "<!-- history:summary:start -->"
CARD_SUMMARY_END = "<!-- history:summary:end -->"
CARD_AUCTION_START = "<!-- history:auction:start -->"
CARD_AUCTION_END = "<!-- history:auction:end -->"
CARD_SOURCES_START = "<!-- history:sources:start -->"
CARD_SOURCES_END = "<!-- history:sources:end -->"
CARD_QUESTIONS_START = "<!-- history:questions:start -->"
CARD_QUESTIONS_END = "<!-- history:questions:end -->"


# ---------------------------------------------------------------------------
# Config & State I/O
# ---------------------------------------------------------------------------

def load_source_registry(repo_root: Path) -> dict[str, Any]:
    path = repo_root / "rules" / "history_sources.yaml"
    if not path.exists():
        raise FileNotFoundError(f"Missing source registry: {path}")
    data = load_yaml_file(path)
    if not isinstance(data, dict) or "sources" not in data:
        raise ValueError(f"Invalid source registry format: {path}")
    return data


def source_map(registry: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {str(s["id"]): s for s in registry.get("sources", [])}


def load_json_state(path: Path, default: dict[str, Any]) -> dict[str, Any]:
    if not path.exists():
        return json.loads(json.dumps(default))
    return json.loads(path.read_text(encoding="utf-8"))


def save_json_state(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    path.write_text(text, encoding="utf-8", newline="\n")


def empty_lot_history() -> dict[str, Any]:
    return {"schema_version": 1, "updated_at": None, "vehicles": {}}


def empty_source_metrics() -> dict[str, Any]:
    return {"schema_version": 1, "updated_at": None, "sources": {}}


# ---------------------------------------------------------------------------
# Parsing & Normalization (Money, Dates/TZ, Lot IDs, Sale Types, Statuses)
# ---------------------------------------------------------------------------

def utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def parse_iso_utc(raw: str | None) -> datetime | None:
    if not raw:
        return None
    s = str(raw).strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            return dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        return None


def parse_usd(raw: Any) -> tuple[int | None, str]:
    """Parse USD amount strictly separating explicit $0 from missing/null."""
    if raw is None:
        return None, "missing"
    if isinstance(raw, bool):
        return None, "missing"
    if isinstance(raw, (int, float)):
        val = int(round(raw))
        return val, ("explicit_zero" if val == 0 else "amount")
    s = str(raw).strip()
    if not s or s.lower() in ("-", "---", "n/a", "na", "null", "none", "tbd", "unknown", "?"):
        return None, "missing"
    low = s.lower()
    if any(k in low for k in ("no bids", "no bid", "ბიდები ჯერ არაა")):
        return 0, "explicit_zero"
    # Extract integer dollar figure (handles "$10,275", "10 275 USD", "$0.00")
    cleaned = re.sub(r"\.(?:00)\b", "", s)
    cleaned = cleaned.replace(",", "").replace("\u00a0", "").replace(" ", "")
    m = re.search(r"(-?\d+)", cleaned)
    if not m:
        return None, "missing"
    val = int(m.group(1))
    if val < 0:
        return None, "missing"
    return val, ("explicit_zero" if val == 0 else "amount")


def canonical_auction(auction: str | None, lot_id: str | None = None) -> str | None:
    if auction:
        low = str(auction).strip().lower()
        if "iaa" in low:
            return "IAAI"
        if "copart" in low:
            return "Copart"
        if low in ("other",):
            return "Other"
    if lot_id:
        s = str(lot_id).strip()
        if s.startswith("0-"):
            return "IAAI"
        if s.startswith("1-"):
            return "Copart"
    return None


def canonical_lot_id(lot_id: str | None, auction: str | None = None) -> str | None:
    if not lot_id:
        return None
    s = str(lot_id).strip().lstrip("#")
    if LOT_ID_RE.match(s):
        return s
    digits = re.sub(r"\D+", "", s)
    if not digits:
        return s
    au = canonical_auction(auction)
    if au == "IAAI":
        return f"0-{digits}"
    if au == "Copart":
        return f"1-{digits}"
    return digits


def raw_lot_number(lot_id: str | None) -> str | None:
    if not lot_id:
        return None
    s = str(lot_id).strip().lstrip("#")
    if re.match(r"^[01]-\d+$", s):
        return s.split("-", 1)[1]
    return re.sub(r"\D+", "", s) or s


def normalize_sale_type(raw: str | None) -> str | None:
    if not raw:
        return None
    low = str(raw).strip().lower()
    if not low or low in ("-", "---", "n/a", "unknown", "null", "none"):
        return None
    if "pure" in low or "no reserve" in low or "without reserve" in low:
        return "Pure Sale"
    if "minimum" in low or "reserve" in low:
        return "On Minimum Bid"
    if "approval" in low or "if bid" in low:
        return "On Approval"
    return str(raw).strip()


def normalize_status(raw: str | None) -> str | None:
    if not raw:
        return None
    low = str(raw).strip().lower()
    if not low or low in ("-", "---", "n/a", "null", "none"):
        return None
    if "not sold" in low or "unsold" in low or "no sale" in low:
        return "Not Sold"
    if re.search(r"\b(?:delisted|canceled|cancelled|withdrawn|removed)\b", low) or "lot removed" in low:
        return "Delisted"
    if "on approval" in low or "sold on approval" in low or "if bid" in low:
        return "On Approval"
    if "pending" in low or "awaiting" in low:
        return "Result Pending"
    if "relist" in low:
        return "Relisted"
    if re.search(r"\bsold\b", low):
        return "Sold"
    if "live" in low:
        return "Live"
    if "timed" in low:
        return "Timed"
    if "upcoming" in low or "scheduled" in low or "on auction" in low or "listed" in low or "active" in low:
        return "Upcoming"
    if "minimum" in low:
        # Often used as sale type rather than completion status
        return "Upcoming"
    return str(raw).strip()


def normalize_bid_type(raw: str | None) -> str | None:
    if not raw:
        return None
    low = str(raw).strip().lower()
    if not low or low in ("-", "---", "null", "none"):
        return None
    if "start" in low:
        return "Starting Bid"
    if "pre-bid" in low or "prebid" in low or "pre bid" in low:
        return "Last Pre-bid"
    if "timed" in low:
        return "Timed Result"
    if "sold" in low:
        return "Sold Price"
    if "final" in low or "highest" in low or "high bid" in low:
        return "Final Bid"
    if "current" in low:
        return "Current Bid"
    return str(raw).strip()


def _parse_tz_offset(tz_str: str | None) -> tuple[int | None, str | None]:
    if not tz_str:
        return None, None
    s = str(tz_str).strip().upper().strip("()")
    if not s:
        return None, None
    if s in TZ_OFFSETS_HOURS:
        return TZ_OFFSETS_HOURS[s] * 60, s
    m = re.match(r"^(?:GMT|UTC)\s*([+-])\s*(\d{1,2})(?::?(\d{2}))?$", s)
    if m:
        sign = 1 if m.group(1) == "+" else -1
        hrs = int(m.group(2))
        mins = int(m.group(3) or "0")
        return sign * (hrs * 60 + mins), s
    m2 = re.match(r"^([+-])(\d{2}):?(\d{2})$", s)
    if m2:
        sign = 1 if m2.group(1) == "+" else -1
        return sign * (int(m2.group(2)) * 60 + int(m2.group(3))), s
    return None, None


def parse_event_datetime(
    raw: str | None,
    source_tz: str | None = None,
    reference_utc: datetime | None = None,
    unlabeled_tz_untrusted: bool = False,
) -> dict[str, Any]:
    """Parse raw auction date/time into normalized GMT without inventing time or timezone."""
    if not raw or not str(raw).strip():
        return {
            "raw": raw,
            "date_iso": None,
            "gmt_iso": None,
            "gmt_display": None,
            "has_time": False,
            "tz_confirmed": False,
            "source_timezone": source_tz,
        }

    text = str(raw).strip()
    ref_year = (reference_utc or datetime.now(timezone.utc)).year

    # Extract embedded timezone token if present
    detected_tz = source_tz
    tz_min, tz_label = _parse_tz_offset(source_tz)
    if tz_min is None:
        m_tz = re.search(
            r"(?:\((GMT[+-]\d{1,2}(?::\d{2})?|UTC[+-]\d{1,2}(?::\d{2})?|GMT|UTC|EST|EDT|CST|CDT|MST|MDT|PST|PDT|AKST|AKDT|HST|CET|CEST|EET|EEST|GET)\)"
            r"|\b(GMT[+-]\d{1,2}(?::\d{2})?|UTC[+-]\d{1,2}(?::\d{2})?|GMT|UTC|EST|EDT|CST|CDT|MST|MDT|PST|PDT|AKST|AKDT|HST|CET|CEST|EET|EEST|GET)\b"
            r"|([+-]\d{2}:?\d{2})$|(Z)$)",
            text,
            re.I,
        )
        if m_tz:
            tok = next(g for g in m_tz.groups() if g)
            tz_min, tz_label = _parse_tz_offset(tok)
            detected_tz = tz_label

    # 1) ISO datetime or date: YYYY-MM-DD[T ]HH:MM[:SS]
    m_iso = re.search(r"(\d{4})-(\d{2})-(\d{2})(?:[T\s]+(\d{1,2}):(\d{2})(?::(\d{2}))?)?", text)
    year = month = day = hour = minute = None
    has_time = False
    if m_iso:
        year, month, day = int(m_iso.group(1)), int(m_iso.group(2)), int(m_iso.group(3))
        if m_iso.group(4) is not None:
            hour, minute = int(m_iso.group(4)), int(m_iso.group(5))
            has_time = True
    else:
        # 2) DD.MM.YYYY[, HH:MM]
        m_eu = re.search(r"(\d{1,2})\.(\d{1,2})\.(\d{4})(?:[,\s]+(\d{1,2}):(\d{2}))?", text)
        if m_eu:
            day, month, year = int(m_eu.group(1)), int(m_eu.group(2)), int(m_eu.group(3))
            if m_eu.group(4) is not None:
                hour, minute = int(m_eu.group(4)), int(m_eu.group(5))
                has_time = True
        else:
            # 3) MM/DD/YYYY [HH:MM am/pm]
            m_us = re.search(
                r"(\d{1,2})/(\d{1,2})/(\d{4})(?:[,\s]+(\d{1,2}):(\d{2})\s*(am|pm)?)?",
                text,
                re.I,
            )
            if m_us:
                month, day, year = int(m_us.group(1)), int(m_us.group(2)), int(m_us.group(3))
                if m_us.group(4) is not None:
                    hour, minute = int(m_us.group(4)), int(m_us.group(5))
                    ampm = (m_us.group(6) or "").lower()
                    if ampm == "pm" and hour != 12:
                        hour += 12
                    elif ampm == "am" and hour == 12:
                        hour = 0
                    has_time = True
            else:
                # 4) Named month: "Thu Dec 24, 8:30am (CST)" or "Tue. Dec 29, 2026 10:00 PM GMT+4" or "Dec 17, 2026"
                m_mon = re.search(
                    r"\b(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)[a-z]*\.?\s+(\d{1,2})(?:,?\s+(\d{4}))?",
                    text,
                    re.I,
                )
                if m_mon:
                    month = MONTH_MAP[m_mon.group(1).lower()[:3]]
                    day = int(m_mon.group(2))
                    year = int(m_mon.group(3)) if m_mon.group(3) else ref_year
                    m_tm = re.search(r"(\d{1,2}):(\d{2})\s*(am|pm)?", text, re.I)
                    if m_tm:
                        hour, minute = int(m_tm.group(1)), int(m_tm.group(2))
                        ampm = (m_tm.group(3) or "").lower()
                        if ampm == "pm" and hour != 12:
                            hour += 12
                        elif ampm == "am" and hour == 12:
                            hour = 0
                        has_time = True

    if year is None or month is None or day is None:
        return {
            "raw": raw,
            "date_iso": None,
            "gmt_iso": None,
            "gmt_display": None,
            "has_time": False,
            "tz_confirmed": False,
            "source_timezone": detected_tz,
        }

    # If unlabeled timezone from untrusted TZ source (e.g., AtlanticMOTO CET), downgrade to date-only!
    if has_time and tz_min is None:
        if unlabeled_tz_untrusted:
            return {
                "raw": raw,
                "date_iso": f"{year:04d}-{month:02d}-{day:02d}",
                "gmt_iso": None,
                "gmt_display": f"{year:04d}-{month:02d}-{day:02d} (TZ не подтверждён)",
                "has_time": False,
                "tz_confirmed": False,
                "source_timezone": None,
            }
        # Unknown TZ: do not fabricate GMT precision
        return {
            "raw": raw,
            "date_iso": f"{year:04d}-{month:02d}-{day:02d}",
            "gmt_iso": None,
            "gmt_display": f"{year:04d}-{month:02d}-{day:02d} {hour:02d}:{minute:02d} (TZ?)",
            "has_time": True,
            "tz_confirmed": False,
            "source_timezone": None,
        }

    if not has_time:
        date_iso = f"{year:04d}-{month:02d}-{day:02d}"
        return {
            "raw": raw,
            "date_iso": date_iso,
            "gmt_iso": None,
            "gmt_display": date_iso,
            "has_time": False,
            "tz_confirmed": False,
            "source_timezone": detected_tz,
        }

    local_dt = datetime(year, month, day, hour or 0, minute or 0, tzinfo=timezone(timedelta(minutes=tz_min or 0)))
    gmt_dt = local_dt.astimezone(timezone.utc)
    return {
        "raw": raw,
        "date_iso": gmt_dt.strftime("%Y-%m-%d"),
        "gmt_iso": gmt_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "gmt_display": gmt_dt.strftime("%Y-%m-%d %H:%M GMT"),
        "has_time": True,
        "tz_confirmed": True,
        "source_timezone": tz_label,
    }


def format_human_time_and_countdown(
    gmt_iso: str | None,
    date_iso: str | None,
    observed_utc: datetime,
    tz_offset_hours: int = 4,
    tz_label: str = "Asia/Tbilisi",
) -> dict[str, Any]:
    """Format GMT + human TZ display and non-negative countdown (HISTORY.md §8)."""
    if not gmt_iso:
        return {
            "gmt": date_iso or "TBD",
            "local": date_iso or "TBD",
            "countdown": "TBD",
            "is_past": False,
        }
    dt = parse_iso_utc(gmt_iso)
    if dt is None:
        return {"gmt": date_iso or "TBD", "local": date_iso or "TBD", "countdown": "TBD", "is_past": False}
    local_dt = dt.astimezone(timezone(timedelta(hours=tz_offset_hours)))
    delta = dt - observed_utc
    total_sec = int(delta.total_seconds())
    if total_sec <= 0:
        return {
            "gmt": dt.strftime("%Y-%m-%d %H:%M GMT"),
            "local": local_dt.strftime("%Y-%m-%d %H:%M") + f" ({tz_label})",
            "countdown": "прошло",
            "is_past": True,
        }
    days, rem = divmod(total_sec, 86400)
    hours, rem = divmod(rem, 3600)
    mins = rem // 60
    cd = f"{days}d {hours}h {mins}m" if days else f"{hours}h {mins}m"
    return {
        "gmt": dt.strftime("%Y-%m-%d %H:%M GMT"),
        "local": local_dt.strftime("%Y-%m-%d %H:%M") + f" ({tz_label})",
        "countdown": cd,
        "is_past": False,
    }


# ---------------------------------------------------------------------------
# Repository Lot Discovery (SSOT: registry/vehicles/ + registry/lots/)
# ---------------------------------------------------------------------------

def _parse_utc_ts(raw: Any) -> datetime | None:
    if not raw:
        return None
    dt = parse_iso_utc(str(raw))
    if dt is not None:
        return dt
    parsed = reg.parse_gmt_datetime(raw)
    return parsed[0] if parsed is not None else None


def discover_target_lots(
    repo_root: Path,
    offline: bool = False,  # kept for CLI compatibility; discovery is always local SSOT
) -> list[dict[str, Any]]:
    """Discover all lots from registry/lots/ joined with registry/vehicles/ (independent of searches/*.yaml)."""
    del offline
    vehicles = reg.load_all_vehicles(repo_root)
    lots = reg.load_all_lots(repo_root)

    line_latest_seen: dict[str, tuple[datetime, str]] = {}
    for lot in lots.values():
        line_key = str(lot.get("line") or "")
        ls_raw = lot.get("last_seen_at")
        ls_dt = _parse_utc_ts(ls_raw)
        if line_key and ls_dt is not None:
            prev = line_latest_seen.get(line_key)
            if prev is None or ls_dt > prev[0]:
                line_latest_seen[line_key] = (ls_dt, str(ls_raw))

    # Also consult `state/monitor_runs.json` so 0-lot MONITOR runs advance `line_latest_seen`
    # and `is_stale_listing` detects lots that vanished even when no passing lots remained.
    monitor_runs_path = repo_root / "state" / "monitor_runs.json"
    if monitor_runs_path.is_file():
        try:
            mr_data = json.loads(monitor_runs_path.read_text(encoding="utf-8"))
        except Exception:
            mr_data = {}
        runs_map = mr_data.get("runs") if isinstance(mr_data, dict) else None
        if isinstance(runs_map, dict):
            for run_entry in runs_map.values():
                if not isinstance(run_entry, dict):
                    continue
                line_key = str(run_entry.get("line") or "")
                obs_raw = run_entry.get("last_observed_at")
                obs_dt = _parse_utc_ts(obs_raw)
                if line_key and obs_dt is not None:
                    prev = line_latest_seen.get(line_key)
                    if prev is None or obs_dt > prev[0]:
                        line_latest_seen[line_key] = (obs_dt, str(obs_raw))

    out: list[dict[str, Any]] = []
    for lid, lot in sorted(lots.items()):
        vin = str(lot["vin"]).upper()
        line = str(lot.get("line") or "")
        veh_obj = vehicles.get(vin)
        veh = (veh_obj or {}).get("vehicle") or {}
        lst = lot.get("listing") or {}
        hist = lot.get("history") or {}

        trim_s = reg._trim_display(veh) if veh else None
        out.append({
            "lot_id": lid,
            "vin": vin,
            "auction": lot.get("platform") or canonical_auction(None, lid),
            "line": line,
            "search": line,
            "make": veh.get("make"),
            "model": veh.get("model"),
            "year": veh.get("year"),
            "trim": trim_s,
            "auction_state": str(lot.get("auction_state") or "upcoming"),
            "decision": str(lot.get("decision") or "new"),
            "decision_reason": lot.get("decision_reason"),
            "iaai_item_id": hist.get("iaai_item_id") if isinstance(hist, dict) else None,
            "card_path": lot.get("_path"),
            "vehicle_path": (veh_obj or {}).get("_path"),
            "url": lot.get("url"),
            "last_seen_at": lot.get("last_seen_at"),
            "line_latest_seen_at": line_latest_seen[line][1] if line in line_latest_seen else None,
            "snapshot_auction_start_gmt": (hist.get("current_resolved") or {}).get("live_at_gmt") or lst.get("auction_start_gmt"),
            "snapshot_current_bid_usd": lst.get("current_bid_usd"),
            "snapshot_buy_now_usd": lst.get("buy_now_usd"),
            "history": hist if isinstance(hist, dict) and hist else None,
            "external_history_rounds": list((veh_obj or {}).get("external_history_rounds") or []),
        })
    return out


# ---------------------------------------------------------------------------
# Subcommand: plan
# ---------------------------------------------------------------------------

def _source_available_in_env(src: dict[str, Any], env: str) -> bool:
    prereq = (src.get("access") or {}).get("env_prereq") or {}
    val = str(prereq.get(env, "unknown")).lower()
    return val in ("ok", "warmup_required", "partial")


def _max_source_weight(src: dict[str, Any]) -> float:
    weights = src.get("weights") or {}
    return max((float(v) for v in weights.values()), default=0.0)


def _slugify_url_part(value: Any) -> str:
    s = str(value or "").strip().lower()
    s = re.sub(r"[^a-z0-9]+", "-", s).strip("-")
    return s


def _normalize_source_url(sid: str, url: Any) -> str | None:
    if not isinstance(url, str):
        return None
    u = url.strip()
    if not u:
        return None
    if sid == "bid_rider":
        u = re.sub(r"^https?://bid-rider\.com/vin/", "https://bid-rider.com/en/vin/", u, flags=re.I)
    return u


def _is_concrete_source_url(url: Any, src: dict[str, Any] | None = None) -> bool:
    if not isinstance(url, str):
        return False
    u = url.strip()
    if not (u.startswith("http://") or u.startswith("https://")):
        return False
    norm = u.rstrip("/").lower()
    if src:
        for key in ("base_url", "search_url"):
            ref = str(src.get(key) or "").strip().rstrip("/").lower()
            if ref and norm == ref:
                return False
        if src.get("id") == "bid_rider" and norm in ("https://bid-rider.com", "https://bid-rider.com/en"):
            return False
    return True


def _format_source_url(
    src: dict[str, Any],
    lot: dict[str, Any],
    iaai_item_id: str | None = None,
    vehicle: dict[str, Any] | None = None,
    *,
    concrete_only: bool = False,
) -> str | None:
    vin = str(lot.get("vin") or "").strip().upper()
    lid = str(lot.get("lot_id") or "").strip()
    raw_id = raw_lot_number(lid) or ""
    veh_inner = (vehicle or {}).get("vehicle") if isinstance((vehicle or {}).get("vehicle"), dict) else (vehicle or {})
    make = veh_inner.get("make") or lot.get("make")
    model = veh_inner.get("model") or lot.get("model")
    year = veh_inner.get("year") or lot.get("year")
    make_slug = _slugify_url_part(make)
    model_slug = _slugify_url_part(model)
    year_s = str(year).strip() if year is not None else ""

    if src["id"] == "bidcars":
        lot_url = str(lot.get("url") or "").strip()
        if lot_url.startswith("https://bid.cars/") and _is_concrete_source_url(lot_url, src):
            return lot_url

    if src["id"] == "iaai" and iaai_item_id and src.get("item_url_template"):
        return str(src["item_url_template"]).format(item_id=str(iaai_item_id).strip())

    tmpl = src.get("vin_url_template")
    if not tmpl:
        return None if concrete_only else (src.get("search_url") or src.get("base_url"))

    tmpl_s = str(tmpl)
    values = {
        "vin": vin,
        "lot_id": lid,
        "raw_lot_id": raw_id,
        "stock_id": raw_id,
        "make_slug": make_slug,
        "model_slug": model_slug,
        "year": year_s,
    }
    needed_fields = [fname for _, fname, _, _ in string.Formatter().parse(tmpl_s) if fname]
    if any(not values.get(fname) for fname in needed_fields):
        return None if concrete_only else (src.get("search_url") or src.get("base_url"))

    try:
        formatted = tmpl_s.format(**values)
    except KeyError:
        return None if concrete_only else (src.get("search_url") or src.get("base_url"))
    if concrete_only and not _is_concrete_source_url(formatted, src):
        return None
    return formatted


def build_history_sources(
    coverage_entries: dict[str, Any],
    lot: dict[str, Any],
    vehicle: dict[str, Any] | None,
    smap: dict[str, dict[str, Any]],
    registry_order: list[str],
    existing_sources: list[dict[str, Any]] | None = None,
    iaai_item_id: str | None = None,
) -> list[dict[str, str]]:
    """Build sorted list of confirmed history sources ({id, name, url}) for a lot card.

    Strictly includes only sources with coverage == 'Data found' and a concrete
    VIN/lot page URL (never bare base_url/search_url, never 'No records' or 'Unavailable').
    """
    rank = {sid: idx for idx, sid in enumerate(registry_order)}
    by_id: dict[str, dict[str, str]] = {}

    for item in existing_sources or []:
        if not isinstance(item, dict):
            continue
        sid = str(item.get("id") or "").strip()
        url = _normalize_source_url(sid, item.get("url")) or ""
        src = smap.get(sid)
        if sid and _is_concrete_source_url(url, src):
            by_id[sid] = {
                "id": sid,
                "name": str(item.get("name") or (src or {}).get("name") or sid),
                "url": url,
            }

    effective_iaai_id = iaai_item_id or ((lot.get("history") or {}).get("iaai_item_id") if isinstance(lot.get("history"), dict) else None)
    for sid, entry in (coverage_entries or {}).items():
        src = smap.get(sid)
        if isinstance(entry, dict):
            cov = str(entry.get("coverage") or "").strip()
            raw_url = _normalize_source_url(sid, entry.get("url"))
        else:
            cov = str(entry or "").strip()
            raw_url = None

        if cov == "Data found":
            resolved_url: str | None = None
            if _is_concrete_source_url(raw_url, src):
                resolved_url = str(raw_url).strip()
            elif src:
                resolved_url = _format_source_url(
                    src, lot, iaai_item_id=effective_iaai_id, vehicle=vehicle, concrete_only=True
                )
            if resolved_url:
                by_id[sid] = {
                    "id": sid,
                    "name": str((src or {}).get("name") or sid),
                    "url": resolved_url,
                }
        elif cov == "No records":
            by_id.pop(sid, None)
        # For Unavailable (*), neither add nor erase a previously confirmed page URL.

    return sorted(by_id.values(), key=lambda x: (rank.get(x["id"], 999), x["id"]))


def cmd_plan(args: argparse.Namespace) -> int:
    repo_root = Path(args.repo_root).resolve()
    registry_cfg = load_source_registry(repo_root)
    smap = source_map(registry_cfg)
    now_utc = parse_iso_utc(args.now) or datetime.now(timezone.utc)

    discovered = discover_target_lots(repo_root, offline=args.offline)
    explicit_tokens: set[str] = set()
    if args.lots:
        for tok in re.split(r"[,\s]+", args.lots.strip()):
            if tok:
                explicit_tokens.add(tok.upper())

    decision_filter: set[str] | None = None
    if args.decision:
        decision_filter = {t.strip().lower() for t in re.split(r"[,\s]+", args.decision.strip()) if t.strip()}

    selected: list[dict[str, Any]] = []
    skipped_final = 0
    skipped_rejected = 0
    for lot in discovered:
        lid_u = lot["lot_id"].upper()
        vin_u = (lot.get("vin") or "").upper()
        is_explicit = bool(explicit_tokens and (lid_u in explicit_tokens or (vin_u and vin_u in explicit_tokens)))

        if explicit_tokens and not is_explicit:
            continue
        if not is_explicit:
            if lot["auction_state"] in reg.FINAL_AUCTION_STATES:
                skipped_final += 1
                continue
            if lot["decision"] == "rejected":
                skipped_rejected += 1
                continue
            if decision_filter and lot["decision"] not in decision_filter:
                continue
            if args.search and lot.get("line") != args.search:
                continue
            if args.only_unverified and lot.get("history"):
                continue
            if args.upcoming_hours is not None:
                dt_info_u = parse_event_datetime(lot.get("snapshot_auction_start_gmt"), "GMT", now_utc)
                dt_obj_u = parse_iso_utc(dt_info_u.get("gmt_iso"))
                if dt_obj_u is None:
                    continue
                hours_left = (dt_obj_u - now_utc).total_seconds() / 3600.0
                if hours_left > args.upcoming_hours:
                    continue

        dt_info = parse_event_datetime(lot.get("snapshot_auction_start_gmt"), "GMT", now_utc)
        dt_obj = parse_iso_utc(dt_info.get("gmt_iso"))
        date_iso = dt_info.get("date_iso")
        is_overdue = bool(
            lot.get("auction_state") in ("upcoming", "live")
            and (
                (dt_obj is not None and dt_obj < now_utc)
                or (dt_obj is None and date_iso is not None and date_iso < now_utc.strftime("%Y-%m-%d"))
            )
        )
        last_seen_dt = _parse_utc_ts(lot.get("last_seen_at"))
        line_latest_dt = _parse_utc_ts(lot.get("line_latest_seen_at"))
        is_stale_listing = bool(
            last_seen_dt is not None
            and line_latest_dt is not None
            and (line_latest_dt - last_seen_dt) > timedelta(hours=1)
            and lot.get("auction_state") in ("upcoming", "live")
        )
        needs_lifecycle_check = bool(
            is_overdue
            or is_stale_listing
            or lot.get("auction_state") == "pending_result"
        )

        vstate = lot.get("history") or {}
        lot["has_baseline"] = bool(vstate)
        lot["iaai_item_id"] = lot.get("iaai_item_id") or vstate.get("iaai_item_id")
        lot["open_conflicts"] = vstate.get("unresolved_conflicts") or []
        lot["is_overdue"] = is_overdue
        lot["is_stale_listing"] = is_stale_listing
        lot["needs_lifecycle_check"] = needs_lifecycle_check
        lot["needs_escalation"] = bool(
            lot["open_conflicts"]
            or needs_lifecycle_check
            or vstate.get("latest_status") == "Result Pending"
            or (vstate.get("sale_type") == "On Minimum Bid" and vstate.get("seller_reserve_usd") is None)
        )
        selected.append(lot)

    # Priority: bidding (0) -> watching (1) -> new (2), lifecycle checks first within group, then nearest event, then lot_id
    prio_map = {"bidding": 0, "watching": 1, "new": 2, "rejected": 3}

    def sort_key(item: dict[str, Any]) -> tuple[int, int, str, str]:
        ev = str(item.get("snapshot_auction_start_gmt") or "9999-99-99 99:99")
        return (
            prio_map.get(item.get("decision", "new"), 9),
            0 if item.get("needs_lifecycle_check") else 1,
            ev,
            item["lot_id"],
        )

    selected.sort(key=sort_key)

    env = args.env
    cf_policy = registry_cfg.get("cf_challenge_policy") or {}
    budget = registry_cfg.get("query_budget") or {}
    max_core = int(budget.get("pass1_core_max_sources_per_lot", 4))
    pass1_order_list = budget.get("pass1_preferred_order") or ["vinscan", "finalbid", "statvin", "copart", "iaai"]
    pass1_rank = {sid: idx for idx, sid in enumerate(pass1_order_list)}
    pass2_esc_list = budget.get("pass2_escalation_sources") or ["bidcars", "lesniewski", "statvin", "cleaned_vin"]

    registry = registry_cfg
    skipped_sold = skipped_final + skipped_rejected

    # Build domain-grouped plan
    http_pass: dict[str, list[dict[str, Any]]] = defaultdict(list)
    browser_domains: dict[str, list[dict[str, Any]]] = defaultdict(list)
    escalation_domains: dict[str, list[dict[str, Any]]] = defaultdict(list)

    for lot in selected:
        au = lot.get("auction") or canonical_auction(None, lot["lot_id"])
        # Pass 1: HTTP SSR fast check
        for sid in ("bid_rider",):
            src = smap.get(sid)
            if src and _source_available_in_env(src, "http_direct"):
                http_pass[sid].append({
                    "lot_id": lot["lot_id"],
                    "vin": lot.get("vin"),
                    "auction": au,
                    "url": _format_source_url(src, lot),
                })

        # Pass 1: Core sources ordered by pass1_preferred_order (BidCars moved to Pass 2 escalation)
        candidates = []
        for src in registry.get("sources", []):
            if src["id"] not in pass1_rank:
                continue
            if au and au not in (src.get("auctions") or []):
                continue
            if not _source_available_in_env(src, env):
                continue
            w = _max_source_weight(src)
            if w >= 0.70:
                candidates.append((w, src))
        candidates.sort(key=lambda pair: (pass1_rank.get(pair[1]["id"], 50), -pair[0]))

        # For recheck mode without triggers, keep core tighter (top 3); baseline gets up to max_core
        core_limit = 3 if (args.mode == "recheck" and lot["has_baseline"] and not lot["needs_escalation"]) else max_core
        chosen_ids: set[str] = set()
        for _, src in candidates[:core_limit]:
            chosen_ids.add(src["id"])
            browser_domains[src["id"]].append({
                "lot_id": lot["lot_id"],
                "vin": lot.get("vin"),
                "auction": au,
                "url": _format_source_url(src, lot, iaai_item_id=lot.get("iaai_item_id")),
                "cf_warmup": bool((src.get("access") or {}).get("cf_warmup", False)),
                "guards": src.get("guards") or [],
            })

        # Pass 2: Escalation candidates (on trigger, past rounds, or explicit calibration)
        if lot["needs_escalation"] or args.mode == "calibration":
            esc_ids = list(pass2_esc_list)
            if args.mode == "calibration":
                esc_ids.extend(["atlanticmoto", "usauto", "rcmotorsports", "allcarhistory"])
            for sid in esc_ids:
                src = smap.get(sid)
                if not src or sid in chosen_ids:
                    continue
                if not _source_available_in_env(src, env):
                    continue
                escalation_domains[sid].append({
                    "lot_id": lot["lot_id"],
                    "vin": lot.get("vin"),
                    "auction": au,
                    "url": _format_source_url(src, lot),
                    "cf_warmup": bool((src.get("access") or {}).get("cf_warmup", False)),
                    "trigger": "calibration" if args.mode == "calibration" else "escalation",
                })

    def _pack_domains(mapping: dict[str, list[dict[str, Any]]]) -> list[dict[str, Any]]:
        order = ["vinscan", "finalbid", "statvin", "copart", "iaai", "bidcars", "lesniewski", "cleaned_vin"]
        keys = sorted(mapping.keys(), key=lambda k: (order.index(k) if k in order else 99, k))
        out = []
        for k in keys:
            src = smap.get(k, {})
            out.append({
                "source": k,
                "name": src.get("name", k),
                "method": (src.get("access") or {}).get("method"),
                "cf_warmup": bool((src.get("access") or {}).get("cf_warmup", False)),
                "wait_timeout_seconds": int(cf_policy.get("wait_timeout_seconds", 600)),
                "count": len(mapping[k]),
                "targets": mapping[k],
            })
        return out

    plan = {
        "schema_version": 1,
        "generated_at": now_utc.replace(microsecond=0).isoformat().replace("+00:00", "Z"),
        "env": env,
        "mode": args.mode,
        "total_discovered": len(discovered),
        "skipped_sold": skipped_sold,
        "selected_count": len(selected),
        "selected_lots": selected,
        "cf_challenge_policy": cf_policy,
        "http_pass": _pack_domains(http_pass),
        "browser_domains": _pack_domains(browser_domains),
        "escalation_domains": _pack_domains(escalation_domains),
    }

    text = json.dumps(plan, ensure_ascii=False, indent=2) + "\n"
    if args.out:
        Path(args.out).parent.mkdir(parents=True, exist_ok=True)
        Path(args.out).write_text(text, encoding="utf-8", newline="\n")
    else:
        print(text, end="")
    return EXIT_OK


# ---------------------------------------------------------------------------
# Subcommand: fetch-http (zero-browser HTTP SSR fetcher)
# ---------------------------------------------------------------------------

def _strip_html_lines(body: str) -> list[str]:
    body = re.sub(r"<script[^>]*>.*?</script>", " ", body, flags=re.S | re.I)
    body = re.sub(r"<style[^>]*>.*?</style>", " ", body, flags=re.S | re.I)
    txt = html.unescape(re.sub(r"<[^>]+>", "\n", body))
    return [re.sub(r"\s+", " ", ln).strip() for ln in txt.splitlines() if ln.strip()]


def _parse_bid_rider(vin: str, body: str, url: str, observed_at: str) -> dict[str, Any]:
    lines = _strip_html_lines(body)
    joined = "\n".join(lines)
    if vin.upper() not in joined.upper():
        return {"vin": vin, "source": "bid_rider", "source_url": url, "coverage": "No records", "observed_at": observed_at}

    summary_line = next(
        (ln for ln in lines if "лот #" in ln.lower() or "lot #" in ln.lower() or "buy now" in ln.lower()),
        "",
    )
    parse_scope = summary_line or joined
    m_au = re.search(r"(?:виставлене на|выставлено на|listed on)\s+(IAAI|Copart)\b", parse_scope, re.I)
    if m_au:
        au = "IAAI" if m_au.group(1).upper() == "IAAI" else "Copart"
    else:
        au = "Copart" if re.search(r"\bCopart\b", parse_scope) and not re.search(r"\bIAAI\b", parse_scope) else (
            "IAAI" if re.search(r"\bIAAI\b", parse_scope) and not re.search(r"\bCopart\b", parse_scope) else None
        )
    m_lot = re.search(r"(?:лот|lot)\s*#?(\d{6,10})", parse_scope, re.I)
    lid = canonical_lot_id(m_lot.group(1), au) if m_lot else None
    m_date = re.search(r"(?:торги|auction)\s+(\d{2}\.\d{2}\.\d{4})", parse_scope, re.I)
    m_bid = re.search(r"(?:поточна ставка|текущая ставка|current bid)\s*\$?\s*([\d\s,]+)", parse_scope, re.I)
    m_bn = re.search(r"Buy\s*Now\s*\$?\s*([\d\s,]+)", parse_scope, re.I)
    m_upd = re.search(r"(?:Дані оновлено|Данные обновлены|Updated)\s+(\d{2}\.\d{2}\.\d{4})", joined, re.I)
    m_seller = re.search(r"(?:Продавець|Продавец|Seller):\s*([^.\n]+)", parse_scope, re.I)

    cur_bid = parse_usd(m_bid.group(1))[0] if m_bid else None
    bn = parse_usd(m_bn.group(1))[0] if m_bn else None

    summary_line = summary_line[:220]
    return {
        "vin": vin,
        "auction": au,
        "lot_id": lid,
        "source": "bid_rider",
        "source_url": url,
        "coverage": "Data found",
        "observed_at": observed_at,
        "page_updated_at_raw": m_upd.group(1) if m_upd else None,
        "current": {
            "status": "Upcoming" if m_date else None,
            "sale_type": None,
            "current_bid_usd": cur_bid,
            "buy_now_usd": bn,
            "seller_reserve_usd": None,
            "live_at_raw": m_date.group(1) if m_date else None,
            "live_tz": None,
            "seller": m_seller.group(1).strip() if m_seller else None,
            "evidence": summary_line,
        },
        "rounds": [],
    }


def _fetch_http_one(source_id: str, target: dict[str, Any], observed_at: str) -> dict[str, Any]:
    vin = str(target.get("vin") or "").upper()
    url = str(target.get("url") or "")
    if not url or not vin:
        return {"vin": vin, "source": source_id, "source_url": url, "coverage": "Unavailable (other)", "reason": "missing_url_or_vin", "observed_at": observed_at}
    req = urllib.request.Request(url, headers={"User-Agent": UA_HTTP, "Accept-Language": "en-US,en;q=0.9"})
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            body = resp.read(400000).decode("utf-8", errors="replace")
            final_url = resp.geturl()
    except urllib.error.HTTPError as e:
        cov = "Unavailable (challenge)" if e.code in (403, 429) else "Unavailable (other)"
        return {"vin": vin, "source": source_id, "source_url": url, "coverage": cov, "reason": f"HTTP {e.code}", "observed_at": observed_at}
    except Exception as e:
        err = f"{type(e).__name__}: {e}"
        cov = "Unavailable (env)" if ("getaddrinfo" in err or "11001" in err) else "Unavailable (other)"
        return {"vin": vin, "source": source_id, "source_url": url, "coverage": cov, "reason": err[:120], "observed_at": observed_at}

    if source_id == "bid_rider":
        return _parse_bid_rider(vin, body, final_url, observed_at)

    # Generic lightweight fallback for calibration HTTP SSR sources
    has_vin = vin in body.upper()
    return {
        "vin": vin,
        "auction": target.get("auction"),
        "lot_id": target.get("lot_id"),
        "source": source_id,
        "source_url": final_url,
        "coverage": "Data found" if has_vin else "No records",
        "observed_at": observed_at,
        "current": None,
        "rounds": [],
    }


def cmd_fetch_http(args: argparse.Namespace) -> int:
    plan = json.loads(Path(args.plan).read_text(encoding="utf-8"))
    observed_at = utc_now_iso()
    jobs: list[tuple[str, dict[str, Any]]] = []
    for block in plan.get("http_pass") or []:
        sid = block["source"]
        for t in block.get("targets") or []:
            jobs.append((sid, t))

    records: list[dict[str, Any]] = []
    with ThreadPoolExecutor(max_workers=6) as ex:
        futs = [ex.submit(_fetch_http_one, sid, t, observed_at) for sid, t in jobs]
        for fut in as_completed(futs):
            records.append(fut.result())

    records.sort(key=lambda r: (r.get("vin") or "", r.get("source") or ""))
    payload = {
        "schema_version": 1,
        "observed_at": observed_at,
        "env": "http_direct",
        "records": records,
    }
    text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    if args.out:
        Path(args.out).parent.mkdir(parents=True, exist_ok=True)
        Path(args.out).write_text(text, encoding="utf-8", newline="\n")
    else:
        print(text, end="")
    return EXIT_OK


# ---------------------------------------------------------------------------
# Raw Input Loader (JSON + Compact TSV)
# ---------------------------------------------------------------------------

def load_raw_observations(path: Path) -> dict[str, Any]:
    raw_text = path.read_text(encoding="utf-8")
    stripped = raw_text.lstrip()
    if stripped.startswith("{"):
        data = json.loads(raw_text)
        if not isinstance(data, dict) or "records" not in data:
            raise ValueError(f"Invalid raw history JSON (missing 'records'): {path}")
        return data

    # Compact TSV format:
    # # observed_at=2026-12-23T08:55:00Z env=local_browser
    # record_type\tvin\tauction\tlot_id\tsource\tsource_url\tcoverage\tevent_type\tevent_at_raw\tsource_timezone\tsale_type\tstatus_or_result\tcurrent_bid_usd\tbuy_now_usd\tseller_reserve_usd\tbid_amount_usd\tbid_type\tiaai_item_id\tevidence\treason
    observed_at = utc_now_iso()
    env = "local_browser"
    data_lines: list[str] = []
    for ln in raw_text.splitlines():
        s = ln.strip()
        if not s:
            continue
        if s.startswith("#"):
            m_obs = re.search(r"observed_at=([^\s]+)", s)
            if m_obs:
                observed_at = m_obs.group(1)
            m_env = re.search(r"env=([^\s]+)", s)
            if m_env:
                env = m_env.group(1)
            continue
        data_lines.append(ln)

    reader = csv.DictReader(data_lines, delimiter="\t")
    grouped: dict[tuple[str, str], dict[str, Any]] = {}
    for row in reader:
        rtype = (row.get("record_type") or "current").strip().lower()
        vin = (row.get("vin") or "").strip().upper()
        src = (row.get("source") or "").strip()
        if not vin or not src:
            continue
        key = (vin, src)
        rec = grouped.get(key)
        if rec is None:
            rec = {
                "vin": vin,
                "auction": canonical_auction(row.get("auction"), row.get("lot_id")),
                "lot_id": canonical_lot_id(row.get("lot_id"), row.get("auction")),
                "source": src,
                "source_url": (row.get("source_url") or "").strip() or None,
                "coverage": (row.get("coverage") or "Data found").strip(),
                "reason": (row.get("reason") or "").strip() or None,
                "observed_at": observed_at,
                "iaai_item_id": (row.get("iaai_item_id") or "").strip() or None,
                "current": None,
                "rounds": [],
            }
            grouped[key] = rec
        if row.get("iaai_item_id"):
            rec["iaai_item_id"] = row["iaai_item_id"].strip()
        if rtype == "coverage":
            rec["coverage"] = (row.get("coverage") or rec["coverage"]).strip()
            rec["reason"] = (row.get("reason") or rec["reason"])
        elif rtype == "current":
            ev_type = (row.get("event_type") or "Live").strip().lower()
            is_timed = ev_type == "timed"
            rec["current"] = {
                "status": (row.get("status_or_result") or "").strip() or None,
                "sale_type": (row.get("sale_type") or "").strip() or None,
                "current_bid_usd": (row.get("current_bid_usd") or "").strip() or None,
                "buy_now_usd": (row.get("buy_now_usd") or "").strip() or None,
                "seller_reserve_usd": (row.get("seller_reserve_usd") or "").strip() or None,
                "timed_at_raw": (row.get("event_at_raw") or "").strip() or None if is_timed else None,
                "timed_tz": (row.get("source_timezone") or "").strip() or None if is_timed else None,
                "live_at_raw": (row.get("event_at_raw") or "").strip() or None if not is_timed else None,
                "live_tz": (row.get("source_timezone") or "").strip() or None if not is_timed else None,
                "evidence": (row.get("evidence") or "").strip() or None,
            }
        elif rtype == "round":
            rec["rounds"].append({
                "auction": canonical_auction(row.get("auction"), row.get("lot_id")) or rec["auction"],
                "lot_id": canonical_lot_id(row.get("lot_id"), row.get("auction")) or rec["lot_id"],
                "event_type": (row.get("event_type") or "Auction").strip(),
                "event_at_raw": (row.get("event_at_raw") or "").strip() or None,
                "source_timezone": (row.get("source_timezone") or "").strip() or None,
                "bid_amount_usd": (row.get("bid_amount_usd") or "").strip() or None,
                "bid_type": (row.get("bid_type") or "").strip() or None,
                "seller_reserve_usd": (row.get("seller_reserve_usd") or "").strip() or None,
                "buy_now_usd": (row.get("buy_now_usd") or "").strip() or None,
                "sale_type": (row.get("sale_type") or "").strip() or None,
                "result": (row.get("status_or_result") or "").strip() or None,
                "evidence": (row.get("evidence") or "").strip() or None,
            })

    return {
        "schema_version": 1,
        "observed_at": observed_at,
        "env": env,
        "records": list(grouped.values()),
    }


# ---------------------------------------------------------------------------
# Deterministic Verification & Guard Engine
# ---------------------------------------------------------------------------

def _source_weight(smap: dict[str, dict[str, Any]], source_id: str, metric: str) -> float:
    src = smap.get(source_id)
    if not src:
        return 0.25  # Unknown open-registry source starts cautious until calibrated
    return float((src.get("weights") or {}).get(metric, 0.20))


def _source_feed_group(smap: dict[str, dict[str, Any]], source_id: str) -> str:
    src = smap.get(source_id)
    if not src:
        return "unknown"
    return str(src.get("feed_group") or "unknown")


def _source_guards(smap: dict[str, dict[str, Any]], source_id: str) -> set[str]:
    src = smap.get(source_id)
    if not src:
        return set()
    return set(src.get("guards") or [])


def resolve_metric(
    observations: list[dict[str, Any]],
    policy: dict[str, Any],
) -> dict[str, Any]:
    """Resolve one metric deterministically according to verification_policy."""
    primary_min = float(policy.get("primary_confirm_min_weight", 0.90))
    primary_block = float(policy.get("primary_conflict_block_weight", 0.60))
    indep_min = float(policy.get("independent_confirm_min_weight", 0.70))
    indep_groups = int(policy.get("independent_confirm_min_groups", 2))
    by_source_min = float(policy.get("by_source_min_weight", 0.50))
    outlier_below = float(policy.get("outlier_ignore_below_weight", 0.30))

    valid = [o for o in observations if o.get("value") is not None]
    if not valid:
        return {
            "value": None,
            "verification": "Не установлено",
            "sources": [],
            "conflicts": [],
            "outliers": [],
            "hints": [],
        }

    usable = [o for o in valid if float(o["effective_weight"]) >= by_source_min]
    low = [o for o in valid if float(o["effective_weight"]) < by_source_min]

    if not usable:
        return {
            "value": None,
            "verification": "Не установлено",
            "sources": [],
            "conflicts": [],
            "outliers": [],
            "hints": [
                {
                    "source": o["source"],
                    "value": o["value"],
                    "weight": o["effective_weight"],
                    "guard": o.get("guard_triggered"),
                }
                for o in low
            ],
        }

    # Group usable observations by canonical value
    by_val: dict[Any, list[dict[str, Any]]] = defaultdict(list)
    for o in usable:
        by_val[o["value"]].append(o)

    if len(by_val) == 1:
        val = next(iter(by_val.keys()))
        obs_list = by_val[val]
        has_primary = any(float(o["effective_weight"]) >= primary_min for o in obs_list)
        indep = {
            o["feed_group"]
            for o in obs_list
            if float(o["effective_weight"]) >= indep_min and o["feed_group"] != "unknown"
        }
        verif = "Подтверждено" if (has_primary or len(indep) >= indep_groups) else "По источнику"
        outliers = [
            {"source": o["source"], "value": o["value"], "weight": o["effective_weight"]}
            for o in low
            if o["value"] != val and float(o["effective_weight"]) < outlier_below
        ]
        return {
            "value": val,
            "verification": verif,
            "sources": sorted({o["source"] for o in obs_list}),
            "conflicts": [],
            "outliers": outliers,
            "hints": [],
        }

    # Multiple distinct values among usable sources (>= 0.50): check if primary overrides lower-weight (< 0.60)
    primary_vals = {
        val
        for val, obs_list in by_val.items()
        if any(float(o["effective_weight"]) >= primary_min for o in obs_list)
    }
    if len(primary_vals) == 1:
        pval = next(iter(primary_vals))
        blocking_other = [
            o
            for val, obs_list in by_val.items()
            if val != pval
            for o in obs_list
            if float(o["effective_weight"]) >= primary_block
        ]
        if not blocking_other:
            obs_list = by_val[pval]
            outliers = [
                {"source": o["source"], "value": o["value"], "weight": o["effective_weight"]}
                for o in valid
                if o["value"] != pval
            ]
            return {
                "value": pval,
                "verification": "Подтверждено",
                "sources": sorted({o["source"] for o in obs_list}),
                "conflicts": [],
                "outliers": outliers,
                "hints": [],
            }

    # True unresolved conflict: preserve all versions without arbitrary choice
    conflicts = [
        {
            "value": val,
            "sources": sorted({o["source"] for o in obs_list}),
            "max_weight": max(float(o["effective_weight"]) for o in obs_list),
        }
        for val, obs_list in sorted(by_val.items(), key=lambda kv: (-max(float(o["effective_weight"]) for o in kv[1]), str(kv[0])))
    ]
    return {
        "value": None,
        "verification": "Конфликт",
        "sources": sorted({o["source"] for o in usable}),
        "conflicts": conflicts,
        "outliers": [
            {"source": o["source"], "value": o["value"], "weight": o["effective_weight"]}
            for o in low
            if float(o["effective_weight"]) < outlier_below
        ],
        "hints": [],
    }


# ---------------------------------------------------------------------------
# Subcommand: build (Normalize, Resolve, Deduplicate, Diff, Metrics, Render)
# ---------------------------------------------------------------------------

def _fmt_usd(val: int | None) -> str:
    if val is None:
        return "—"
    return f"${val:,}"


def _build_vehicle_report(
    vin: str,
    records: list[dict[str, Any]],
    lot_meta: dict[str, Any],
    prev_vehicle: dict[str, Any] | None,
    registry: dict[str, Any],
    smap: dict[str, dict[str, Any]],
    observed_utc: datetime,
    tz_offset_hours: int,
    tz_label: str,
    metrics_acc: dict[str, dict[str, int]],
) -> dict[str, Any]:
    policy = registry.get("verification_policy") or {}
    guard_weight = float(policy.get("guard_downgrade_weight", 0.20))

    # Determine canonical auction & lot_id
    auction = lot_meta.get("auction")
    lot_id = lot_meta.get("lot_id")
    iaai_item_id = (prev_vehicle or {}).get("iaai_item_id")
    coverage_by_source: dict[str, dict[str, Any]] = {}

    for rec in records:
        sid = rec["source"]
        if not auction and rec.get("auction"):
            auction = canonical_auction(rec.get("auction"), rec.get("lot_id"))
        if not lot_id and rec.get("lot_id"):
            lot_id = canonical_lot_id(rec.get("lot_id"), auction)
        if rec.get("iaai_item_id"):
            iaai_item_id = str(rec["iaai_item_id"]).strip()

        cov = rec.get("coverage") or "Data found"
        src_cfg = smap.get(sid)
        raw_src_url = _normalize_source_url(sid, rec.get("source_url"))
        if cov == "Data found":
            if _is_concrete_source_url(raw_src_url, src_cfg):
                cov_url = str(raw_src_url).strip()
            elif src_cfg:
                lot_ctx = dict(lot_meta)
                lot_ctx.setdefault("vin", vin)
                if lot_id:
                    lot_ctx.setdefault("lot_id", lot_id)
                cov_url = _format_source_url(src_cfg, lot_ctx, iaai_item_id=iaai_item_id, concrete_only=True)
            else:
                cov_url = None
        else:
            cov_url = str(raw_src_url).strip() if _is_concrete_source_url(raw_src_url, src_cfg) else None
        coverage_by_source[sid] = {
            "source": sid,
            "name": (src_cfg or {}).get("name", sid),
            "coverage": cov,
            "url": cov_url,
            "reason": rec.get("reason"),
        }
        # Track environment & challenge reachability separately from data quality
        m = metrics_acc[sid]
        if cov == "Data found":
            m["data_found"] += 1
        elif cov == "No records":
            m["no_records"] += 1
        elif cov == "Unavailable (env)":
            m["env_unavailable"] += 1
        elif cov == "Unavailable (challenge)":
            m["challenge_unavailable"] += 1
        elif cov.startswith("Unavailable"):
            m["other_unavailable"] += 1

    # Step 1: Collect current-state observations for buy_now FIRST (needed for reserve_conflates_buy_now guard!)
    buy_now_obs: list[dict[str, Any]] = []
    for rec in records:
        cur = rec.get("current")
        if not cur or rec.get("coverage") != "Data found":
            continue
        sid = rec["source"]
        val, _ = parse_usd(cur.get("buy_now_usd"))
        if val is not None:
            buy_now_obs.append({
                "source": sid,
                "value": val,
                "effective_weight": _source_weight(smap, sid, "buy_now"),
                "feed_group": _source_feed_group(smap, sid),
                "evidence": cur.get("evidence"),
            })

    buy_now_res = resolve_metric(buy_now_obs, policy)
    known_buy_now_values: set[int] = set()
    if buy_now_res["value"] is not None:
        known_buy_now_values.add(int(buy_now_res["value"]))
    for c in buy_now_res.get("conflicts") or []:
        known_buy_now_values.add(int(c["value"]))
    # Also include snapshot Buy Now as corroborating Buy Now hint for the guard
    snap_bn, _ = parse_usd(lot_meta.get("snapshot_buy_now_usd"))
    if snap_bn is not None:
        known_buy_now_values.add(snap_bn)

    # Step 2: Collect remaining current-state metrics with guards applied
    cur_bid_obs: list[dict[str, Any]] = []
    reserve_obs: list[dict[str, Any]] = []
    sale_type_obs: list[dict[str, Any]] = []
    status_obs: list[dict[str, Any]] = []
    timed_obs: list[dict[str, Any]] = []
    live_obs: list[dict[str, Any]] = []
    guard_notes: list[str] = []

    for rec in records:
        cur = rec.get("current")
        if not cur or rec.get("coverage") != "Data found":
            continue
        sid = rec["source"]
        guards = _source_guards(smap, sid)
        fg = _source_feed_group(smap, sid)

        cb_val, _ = parse_usd(cur.get("current_bid_usd"))
        if cb_val is not None:
            cur_bid_obs.append({
                "source": sid,
                "value": cb_val,
                "effective_weight": _source_weight(smap, sid, "current_bid"),
                "feed_group": fg,
                "evidence": cur.get("evidence"),
            })

        res_val, _ = parse_usd(cur.get("seller_reserve_usd"))
        bn_val_same, _ = parse_usd(cur.get("buy_now_usd"))
        if res_val is not None:
            w = _source_weight(smap, sid, "seller_reserve")
            g_trig = None
            if (
                "reserve_conflates_buy_now" in guards
                and bn_val_same is None
                and res_val in known_buy_now_values
            ):
                w = min(w, guard_weight)
                g_trig = "reserve_conflates_buy_now"
                metrics_acc[sid]["guard_triggers"] += 1
                guard_notes.append(
                    f"`{sid}` указал `Seller reserve = {_fmt_usd(res_val)}` без отдельного поля `Buy Now` "
                    f"(совпадает с `Buy Now`) → сработал предохранитель `reserve_conflates_buy_now`, вес понижен до `{w:.2f}`."
                )
            reserve_obs.append({
                "source": sid,
                "value": res_val,
                "effective_weight": w,
                "feed_group": fg,
                "guard_triggered": g_trig,
                "evidence": cur.get("evidence"),
            })

        st_val = normalize_sale_type(cur.get("sale_type"))
        if st_val:
            sale_type_obs.append({
                "source": sid,
                "value": st_val,
                "effective_weight": _source_weight(smap, sid, "sale_type"),
                "feed_group": fg,
                "evidence": cur.get("evidence"),
            })

        stat_val = normalize_status(cur.get("status"))
        if stat_val:
            status_obs.append({
                "source": sid,
                "value": stat_val,
                "effective_weight": _source_weight(smap, sid, "final_bid_and_status"),
                "feed_group": fg,
                "evidence": cur.get("evidence"),
            })

        unlabeled_untrusted = "unlabeled_tz_cet" in guards
        if cur.get("timed_at_raw"):
            dt_t = parse_event_datetime(cur.get("timed_at_raw"), cur.get("timed_tz"), observed_utc, unlabeled_untrusted)
            val_t = dt_t["gmt_iso"] or dt_t["date_iso"]
            if val_t:
                w_t = _source_weight(smap, sid, "event_time")
                if not dt_t["tz_confirmed"] and dt_t["has_time"]:
                    w_t = min(w_t, 0.30)
                timed_obs.append({
                    "source": sid,
                    "value": val_t,
                    "effective_weight": w_t,
                    "feed_group": fg,
                    "dt_info": dt_t,
                })

        if cur.get("live_at_raw"):
            dt_l = parse_event_datetime(cur.get("live_at_raw"), cur.get("live_tz"), observed_utc, unlabeled_untrusted)
            val_l = dt_l["gmt_iso"] or dt_l["date_iso"]
            if val_l:
                w_l = _source_weight(smap, sid, "event_time")
                if not dt_l["tz_confirmed"] and dt_l["has_time"]:
                    w_l = min(w_l, 0.30)
                elif not dt_l["has_time"]:
                    # Date-only observation still helpful if no full datetime exists
                    w_l = min(w_l, 0.55)
                live_obs.append({
                    "source": sid,
                    "value": val_l,
                    "effective_weight": w_l,
                    "feed_group": fg,
                    "dt_info": dt_l,
                })

    # Prefer full GMT timestamps when resolving live_at if available (so date-only from VinScan doesn't conflict with GMT from Copart!)
    live_full = [o for o in live_obs if o["dt_info"]["gmt_iso"]]
    if live_full:
        live_res = resolve_metric(live_full, policy)
    else:
        # Also fall back to snapshot GMT if present and matches the date from live_obs
        live_res = resolve_metric(live_obs, policy)
        if live_res["value"] and not str(live_res["value"]).endswith("Z") and lot_meta.get("snapshot_auction_start_gmt"):
            snap_dt = parse_event_datetime(lot_meta["snapshot_auction_start_gmt"], "GMT", observed_utc)
            if snap_dt.get("date_iso") == live_res["value"] and snap_dt.get("gmt_iso"):
                live_res["value"] = snap_dt["gmt_iso"]
                live_res["sources"] = sorted(set(live_res["sources"]) | {"snapshot"})

    timed_full = [o for o in timed_obs if o["dt_info"]["gmt_iso"]]
    timed_res = resolve_metric(timed_full or timed_obs, policy)

    cur_bid_res = resolve_metric(cur_bid_obs, policy)
    reserve_res = resolve_metric(reserve_obs, policy)
    sale_type_res = resolve_metric(sale_type_obs, policy)
    status_res = resolve_metric(status_obs, policy)

    # Record empirical source accuracy & outlier counters
    for resolved, obs_list in (
        (cur_bid_res, cur_bid_obs),
        (buy_now_res, buy_now_obs),
        (reserve_res, reserve_obs),
        (sale_type_res, sale_type_obs),
        (status_res, status_obs),
    ):
        if resolved["verification"] == "Конфликт":
            for sid in resolved["sources"]:
                metrics_acc[sid]["conflicts"] += 1
        elif resolved["value"] is not None:
            for o in obs_list:
                sid = o["source"]
                metrics_acc[sid]["field_observations"] += 1
                if o["value"] == resolved["value"]:
                    metrics_acc[sid]["matches_resolved"] += 1
                elif float(o["effective_weight"]) < float(policy.get("outlier_ignore_below_weight", 0.30)):
                    metrics_acc[sid]["outliers"] += 1

    # Step 3: Deduplicate & merge chronological rounds (including prior saved rounds!)
    round_buckets: dict[tuple[str, str, str], dict[str, Any]] = {}

    # Seed from previous saved rounds (never lose history on re-checks!)
    for pr in (prev_vehicle or {}).get("rounds") or []:
        rkey = (pr.get("lot_id") or lot_id or "", pr.get("date_iso") or "", pr.get("stage") or "Auction")
        round_buckets[rkey] = {
            "auction": pr.get("auction") or auction,
            "lot_id": pr.get("lot_id") or lot_id,
            "date_iso": pr.get("date_iso"),
            "gmt_iso": pr.get("gmt_iso"),
            "stage": pr.get("stage") or "Auction",
            "bid_obs": [],
            "prebid_obs": [],
            "result_obs": [],
            "reserve_obs": [],
            "buy_now_obs": [],
            "carried_over": pr,
        }

    for rec in records:
        if rec.get("coverage") != "Data found":
            continue
        sid = rec["source"]
        guards = _source_guards(smap, sid)
        fg = _source_feed_group(smap, sid)
        seen_source_round_keys: set[tuple[str, str, str, str]] = set()

        for rd in rec.get("rounds") or []:
            r_au = canonical_auction(rd.get("auction"), rd.get("lot_id")) or auction
            r_lid = canonical_lot_id(rd.get("lot_id"), r_au) or lot_id or ""
            dt_r = parse_event_datetime(
                rd.get("event_at_raw"),
                rd.get("source_timezone"),
                observed_utc,
                unlabeled_tz_untrusted=("unlabeled_tz_cet" in guards),
            )
            date_iso = dt_r.get("date_iso") or ""
            ev_raw = (rd.get("event_type") or "Auction").strip()
            stage = "Timed" if ev_raw.lower() == "timed" else ("Live" if ev_raw.lower() == "live" else "Auction")
            r_bid, _ = parse_usd(rd.get("bid_amount_usd"))
            r_btype = normalize_bid_type(rd.get("bid_type"))
            r_res = normalize_status(rd.get("result"))
            r_bn, _ = parse_usd(rd.get("buy_now_usd"))
            r_sr, _ = parse_usd(rd.get("seller_reserve_usd"))

            # Guard: vincheck_duplicates_round — avoid double counting identical round from same source
            dedup_sig = (r_lid, date_iso, stage, r_btype or "")
            if "vincheck_duplicates_round" in guards and dedup_sig in seen_source_round_keys:
                metrics_acc[sid]["guard_triggers"] += 1
                continue
            seen_source_round_keys.add(dedup_sig)

            rkey = (r_lid, date_iso, stage)
            if rkey not in round_buckets:
                round_buckets[rkey] = {
                    "auction": r_au,
                    "lot_id": r_lid,
                    "date_iso": date_iso or None,
                    "gmt_iso": dt_r.get("gmt_iso"),
                    "stage": stage,
                    "bid_obs": [],
                    "prebid_obs": [],
                    "result_obs": [],
                    "reserve_obs": [],
                    "buy_now_obs": [],
                    "carried_over": None,
                }
            bucket = round_buckets[rkey]
            if dt_r.get("gmt_iso") and not bucket.get("gmt_iso"):
                bucket["gmt_iso"] = dt_r["gmt_iso"]

            if r_bid is not None:
                obs_item = {
                    "source": sid,
                    "value": r_bid,
                    "bid_type": r_btype or "Final Bid",
                    "effective_weight": _source_weight(smap, sid, "final_bid_and_status"),
                    "feed_group": fg,
                    "evidence": rd.get("evidence"),
                }
                if r_btype == "Last Pre-bid":
                    bucket["prebid_obs"].append(obs_item)
                else:
                    bucket["bid_obs"].append(obs_item)

            if r_res:
                bucket["result_obs"].append({
                    "source": sid,
                    "value": r_res,
                    "effective_weight": _source_weight(smap, sid, "final_bid_and_status"),
                    "feed_group": fg,
                    "evidence": rd.get("evidence"),
                })

            if r_bn is not None:
                bucket["buy_now_obs"].append({
                    "source": sid,
                    "value": r_bn,
                    "effective_weight": _source_weight(smap, sid, "buy_now"),
                    "feed_group": fg,
                })

            if r_sr is not None:
                w_sr = _source_weight(smap, sid, "seller_reserve")
                if "reserve_conflates_buy_now" in guards and r_bn is None and r_sr in known_buy_now_values:
                    w_sr = min(w_sr, guard_weight)
                bucket["reserve_obs"].append({
                    "source": sid,
                    "value": r_sr,
                    "effective_weight": w_sr,
                    "feed_group": fg,
                })

    # Resolve each chronological round
    resolved_rounds: list[dict[str, Any]] = []
    for rkey in sorted(round_buckets.keys(), key=lambda k: (k[1] or "9999-99-99", k[2], k[0])):
        b = round_buckets[rkey]
        if not b["bid_obs"] and not b["prebid_obs"] and not b["result_obs"] and b["carried_over"]:
            resolved_rounds.append(b["carried_over"])
            continue
        fb_res = resolve_metric(b["bid_obs"], policy)
        pb_res = resolve_metric(b["prebid_obs"], policy)
        st_res = resolve_metric(b["result_obs"], policy)
        bn_r = resolve_metric(b["buy_now_obs"], policy)
        sr_r = resolve_metric(b["reserve_obs"], policy)

        # Harmonize Not Sold vs On Approval nuance: when BidCars says Not Sold & VinScan says On Approval
        # for a past round that was already relisted, note both without losing clarity!
        result_val = st_res["value"]
        result_verif = st_res["verification"]
        result_note = None
        if st_res["verification"] == "Конфликт":
            cvals = {c["value"] for c in st_res["conflicts"]}
            if cvals == {"Not Sold", "On Approval"}:
                result_val = "Not Sold / On Approval"
                result_verif = "По источнику"
                result_note = "BidCars/архивы: Not Sold; VinScan/FinalBid: On Approval"

        all_src = sorted(
            set(fb_res["sources"]) | set(pb_res["sources"]) | set(st_res["sources"])
            | set(bn_r["sources"]) | set(sr_r["sources"])
        )
        resolved_rounds.append({
            "auction": b["auction"],
            "lot_id": b["lot_id"],
            "date_iso": b["date_iso"],
            "gmt_iso": b["gmt_iso"],
            "stage": b["stage"],
            "final_bid_usd": fb_res["value"],
            "final_bid_verification": fb_res["verification"],
            "final_bid_conflicts": fb_res["conflicts"],
            "last_prebid_usd": pb_res["value"],
            "last_prebid_verification": pb_res["verification"],
            "seller_reserve_usd": sr_r["value"],
            "buy_now_usd": bn_r["value"],
            "result": result_val,
            "result_verification": result_verif,
            "result_conflicts": [] if result_note else st_res["conflicts"],
            "result_note": result_note,
            "sources": all_src,
        })

    # Step 4: Strict Sold confirmation check (§5 Step 5)
    has_future_active_round = False
    live_date_iso = (live_res["value"] or "")[:10]
    if status_res["value"] in ("Upcoming", "Active", "Live", "Timed"):
        has_future_active_round = True
    elif live_date_iso and live_date_iso >= observed_utc.strftime("%Y-%m-%d"):
        has_future_active_round = True

    sold_confirmed = False
    sold_conflict_note = None
    latest_past_sold = [r for r in resolved_rounds if r.get("result") == "Sold" and r.get("result_verification") in ("Подтверждено", "По источнику")]
    if status_res["value"] == "Sold" and status_res["verification"] in ("Подтверждено", "По источнику") and not has_future_active_round:
        sold_confirmed = True
    elif latest_past_sold and has_future_active_round:
        sold_conflict_note = (
            "Архив указывает `Sold` по предыдущему раунду, но лот снова активен на предстоящих торгах — "
            "продажа не подтверждена / конфликт источников."
        )

    # Step 5: Reserve display & historical reserve fallback (§5 Step 4)
    prev_hist_reserve = (prev_vehicle or {}).get("last_known_seller_reserve")
    if reserve_res["value"] is not None and reserve_res["verification"] in ("Подтверждено", "По источнику"):
        last_known_reserve = {
            "amount_usd": reserve_res["value"],
            "observed_at": observed_utc.strftime("%Y-%m-%d"),
            "sources": reserve_res["sources"],
        }
        reserve_display = f"{_fmt_usd(reserve_res['value'])} ({reserve_res['verification']})"
    else:
        last_known_reserve = prev_hist_reserve
        if sale_type_res["value"] == "Pure Sale":
            reserve_display = f"Pure Sale (без резерва; {sale_type_res['verification']})"
        elif sale_type_res["value"] == "On Minimum Bid":
            extra = ""
            if prev_hist_reserve:
                extra = f"; ранее {_fmt_usd(prev_hist_reserve['amount_usd'])} на {prev_hist_reserve['observed_at']} (Историческое)"
            hint_parts = [
                f"{h['source']}: {_fmt_usd(h['value'])}"
                for h in (reserve_res.get("hints") or [])
                if not h.get("guard")
            ]
            if hint_parts:
                extra += f"; неподтв. подсказка: {', '.join(hint_parts)}"
            reserve_display = f"резерв есть, сумма неизвестна — On Minimum Bid{extra}"
        elif reserve_res["verification"] == "Конфликт":
            c_str = " / ".join(f"{_fmt_usd(c['value'])} ({', '.join(c['sources'])})" for c in reserve_res["conflicts"])
            reserve_display = f"Конфликт: {c_str}"
        elif prev_hist_reserve:
            reserve_display = (
                f"Не установлено (ранее {_fmt_usd(prev_hist_reserve['amount_usd'])} "
                f"на {prev_hist_reserve['observed_at']} — Историческое)"
            )
        else:
            hint_parts = [
                f"{h['source']}: {_fmt_usd(h['value'])}"
                for h in (reserve_res.get("hints") or [])
                if not h.get("guard")
            ]
            st_note = sale_type_res["value"] or ""
            hint_note = f"неподтв. подсказка: {', '.join(hint_parts)}" if hint_parts else ""
            parts = [p for p in (st_note, hint_note) if p]
            reserve_display = f"Не установлено ({'; '.join(parts)})" if parts else "Не установлено"

    # Step 6: Compute material diff (было -> стало) against previous baseline (§7)
    observed_iso = observed_utc.replace(microsecond=0).isoformat().replace("+00:00", "Z")
    new_snapshot = {
        "lot_id": lot_id,
        "auction": auction,
        "status": "Sold" if sold_confirmed else (status_res["value"] or ("Upcoming" if live_res["value"] else "Unknown")),
        "current_bid_usd": cur_bid_res["value"],
        "buy_now_usd": buy_now_res["value"],
        "seller_reserve_usd": reserve_res["value"],
        "sale_type": sale_type_res["value"],
        "timed_at_gmt": timed_res["value"],
        "live_at_gmt": live_res["value"],
        "rounds_count": len(resolved_rounds),
    }

    is_baseline = prev_vehicle is None
    changes: list[dict[str, Any]] = []
    if not is_baseline:
        prev_snap = prev_vehicle.get("current_resolved") or {}
        diff_fields = [
            ("lot_id", "Номер лота", lambda v: str(v)),
            ("current_bid_usd", "Current Bid", _fmt_usd),
            ("buy_now_usd", "Buy Now", _fmt_usd),
            ("seller_reserve_usd", "Seller Reserve", _fmt_usd),
            ("sale_type", "Тип продажи", lambda v: str(v)),
            ("status", "Статус", lambda v: str(v)),
            ("timed_at_gmt", "Timed", lambda v: str(v)),
            ("live_at_gmt", "Live", lambda v: str(v)),
        ]
        src_for_field = {
            "lot_id": sorted(coverage_by_source.keys()),
            "current_bid_usd": cur_bid_res["sources"],
            "buy_now_usd": buy_now_res["sources"],
            "seller_reserve_usd": reserve_res["sources"],
            "sale_type": sale_type_res["sources"],
            "status": status_res["sources"],
            "timed_at_gmt": timed_res["sources"],
            "live_at_gmt": live_res["sources"],
        }
        for key, label, fmt in diff_fields:
            old_v = prev_snap.get(key)
            new_v = new_snapshot.get(key)
            # Ignore disappearing fields / outages (new_v is None does not mean change to zero!)
            if new_v is None or old_v == new_v:
                continue
            changes.append({
                "field": key,
                "label": label,
                "from": old_v,
                "to": new_v,
                "display": f"{fmt(old_v) if old_v is not None else '—'} → {fmt(new_v)}",
                "detected_at": observed_iso,
                "sources": src_for_field.get(key, []),
            })
        if new_snapshot["rounds_count"] > int(prev_snap.get("rounds_count", 0)):
            changes.append({
                "field": "rounds_count",
                "label": "Новый раунд торгов",
                "from": prev_snap.get("rounds_count", 0),
                "to": new_snapshot["rounds_count"],
                "display": f"{prev_snap.get('rounds_count', 0)} → {new_snapshot['rounds_count']} раундов",
                "detected_at": observed_iso,
                "sources": sorted(coverage_by_source.keys()),
            })

    # Collect unresolved conflicts & open issues
    unresolved_conflicts: list[str] = []
    for label, res in (
        ("Current Bid", cur_bid_res),
        ("Buy Now", buy_now_res),
        ("Seller Reserve", reserve_res),
        ("Тип продажи", sale_type_res),
        ("Статус", status_res),
        ("Live", live_res),
    ):
        if res["verification"] == "Конфликт":
            parts = ", ".join(f"{c['value']} ({'/'.join(c['sources'])})" for c in res["conflicts"])
            unresolved_conflicts.append(f"Конфликт по `{label}`: {parts}")
    if sold_conflict_note:
        unresolved_conflicts.append(sold_conflict_note)

    outliers_summary: list[str] = []
    for label, res in (("Current Bid", cur_bid_res), ("Buy Now", buy_now_res), ("Seller Reserve", reserve_res)):
        for ol in res.get("outliers") or []:
            outliers_summary.append(
                f"Аутлайер `{ol['source']}` (вес {ol['weight']:.2f}) по `{label}`: {_fmt_usd(ol['value'])}"
            )

    # Human time formatting (§8)
    live_fmt = format_human_time_and_countdown(
        live_res["value"] if (live_res["value"] and str(live_res["value"]).endswith("Z")) else None,
        (live_res["value"] or "")[:10] if live_res["value"] else None,
        observed_utc,
        tz_offset_hours,
        tz_label,
    )
    timed_fmt = format_human_time_and_countdown(
        timed_res["value"] if (timed_res["value"] and str(timed_res["value"]).endswith("Z")) else None,
        (timed_res["value"] or "")[:10] if timed_res["value"] else None,
        observed_utc,
        tz_offset_hours,
        tz_label,
    )

    return {
        "vin": vin,
        "lot_id": lot_id,
        "auction": auction,
        "search": lot_meta.get("search"),
        "year": lot_meta.get("year"),
        "trim": lot_meta.get("trim"),
        "url": lot_meta.get("url"),
        "pr_state": lot_meta.get("pr_state"),
        "pr_number": lot_meta.get("pr_number"),
        "branch": lot_meta.get("branch"),
        "card_path": lot_meta.get("card_path"),
        "iaai_item_id": iaai_item_id,
        "observed_at": observed_iso,
        "is_baseline": is_baseline,
        "sold_confirmed": sold_confirmed,
        "current_resolved": new_snapshot,
        "fields": {
            "current_bid": cur_bid_res,
            "buy_now": buy_now_res,
            "seller_reserve": reserve_res,
            "sale_type": sale_type_res,
            "status": status_res,
            "timed": timed_res,
            "live": live_res,
        },
        "reserve_display": reserve_display,
        "last_known_seller_reserve": last_known_reserve,
        "timed_display": timed_fmt,
        "live_display": live_fmt,
        "rounds": resolved_rounds,
        "changes": changes,
        "unresolved_conflicts": unresolved_conflicts,
        "guard_notes": guard_notes,
        "outliers": outliers_summary,
        "coverage": coverage_by_source,
    }


def _fmt_metric_cell(field_res: dict[str, Any], short: bool = False) -> str:
    if field_res["value"] is not None:
        return _fmt_usd(field_res["value"]) if short else f"{_fmt_usd(field_res['value'])} ({field_res['verification']})"
    if field_res["verification"] == "Конфликт" and field_res.get("conflicts"):
        vals = " / ".join(_fmt_usd(c["value"]) for c in field_res["conflicts"])
        return f"Конфликт: {vals}"
    return "—" if short else field_res["verification"]


def _render_card_sections(v: dict[str, Any], total_registry_sources: int) -> dict[str, str]:
    f = v["fields"]
    lot_link = f"[{v['lot_id']}]({v['url']})" if v.get("url") else str(v.get("lot_id") or "—")
    model_str = " ".join(str(x) for x in (v.get("year"), v.get("trim")) if x).strip() or v["vin"]
    cb_str = _fmt_metric_cell(f["current_bid"], short=False)
    bn_str = _fmt_metric_cell(f["buy_now"], short=False)
    st_str = v["current_resolved"]["status"]
    if v["sold_confirmed"]:
        st_str = "**Sold (подтверждено)**"
    timed_str = v["timed_display"]["gmt"] if v["fields"]["timed"]["value"] else "—"
    live_str = v["live_display"]["gmt"]
    if v["live_display"]["countdown"] not in ("TBD", "прошло"):
        live_str = f"{live_str} ({v['live_display']['countdown']})"
    top_srcs = ", ".join(sorted({
        s for fld in ("current_bid", "buy_now", "sale_type", "live") for s in (f[fld]["sources"] or [])
    })) or "—"

    summary_md = (
        f"{CARD_SUMMARY_START}\n"
        f"- **Проверка истории ({v['observed_at']}):** статус `{v['current_resolved']['status']}`, "
        f"Current Bid `{_fmt_usd(f['current_bid']['value'])}`, Buy Now `{_fmt_usd(f['buy_now']['value'])}`, "
        f"резерв: {v['reserve_display']}, раундов в истории: `{len(v['rounds'])}`.\n"
        f"{CARD_SUMMARY_END}"
    )

    auction_lines = [
        CARD_AUCTION_START,
        "### Актуальное состояние и история",
        "",
        f"Проверка на `{v['observed_at']}` (GMT).",
        "",
        "| Модель / год / комплектация | VIN | Аукцион / лот | Статус | Current Bid | Seller Reserve / тип | Buy Now | Timed | Live | Источники |",
        "|---|---|---|---|---|---|---|---|---|---|",
        f"| {model_str} | `{v['vin']}` | {v.get('auction') or '—'} {lot_link} | {st_str} | {cb_str} | {v['reserve_display']} | {bn_str} | {timed_str} | {live_str} | {top_srcs} |",
        "",
        "**История торгов и ставок**",
        "",
        "| Дата / время (GMT) | Площадка и лот | Событие | Ставка и тип | Резерв / Buy Now | Результат | Достоверность / источники |",
        "|---|---|---|---|---|---|---|",
    ]
    if v["rounds"]:
        for r in v["rounds"]:
            dt_s = r.get("gmt_iso") or r.get("date_iso") or "—"
            bid_parts = []
            if r.get("final_bid_usd") is not None:
                bid_parts.append(f"Final Bid {_fmt_usd(r['final_bid_usd'])}")
            if r.get("last_prebid_usd") is not None:
                bid_parts.append(f"Last Pre-bid {_fmt_usd(r['last_prebid_usd'])}")
            bid_s = "; ".join(bid_parts) if bid_parts else "—"
            rbn_parts = []
            if r.get("seller_reserve_usd") is not None:
                rbn_parts.append(f"Res {_fmt_usd(r['seller_reserve_usd'])}")
            if r.get("buy_now_usd") is not None:
                rbn_parts.append(f"BN {_fmt_usd(r['buy_now_usd'])}")
            rbn_s = " / ".join(rbn_parts) if rbn_parts else "—"
            res_s = r.get("result") or "Не установлено"
            if r.get("result_note"):
                res_s = f"{res_s} ({r['result_note']})"
            ver_s = f"{r.get('result_verification') or r.get('final_bid_verification') or '—'} ({', '.join(r.get('sources') or [])})"
            auction_lines.append(
                f"| {dt_s} | {r.get('auction') or '—'} `{r.get('lot_id') or '—'}` | {r.get('stage') or 'Auction'} | {bid_s} | {rbn_s} | {res_s} | {ver_s} |"
            )
    else:
        auction_lines.append("| — | — | — | — | — | Подтверждённые предыдущие торги не обнаружены | — |")

    if v["guard_notes"] or v["outliers"]:
        auction_lines.append("")
        for note in v["guard_notes"] + v["outliers"]:
            auction_lines.append(f"- {note}")
    auction_lines.append(CARD_AUCTION_END)

    cov_rows = sorted(v["coverage"].values(), key=lambda c: c["name"])
    skipped_cnt = max(0, total_registry_sources - len(cov_rows))
    src_lines = [
        CARD_SOURCES_START,
        f"Проверка на `{v['observed_at']}` (опрошено источников: {len(cov_rows)}, `Skipped (budget)`: {skipped_cnt}).",
        "",
        "| Источник | Покрытие | Примечание |",
        "|---|---|---|",
    ]
    for c in cov_rows:
        link = f"[{c['name']}]({c['url']})" if c.get("url") else c["name"]
        src_lines.append(f"| {link} | `{c['coverage']}` | {c.get('reason') or '—'} |")
    src_lines.append(CARD_SOURCES_END)

    q_items: list[str] = []
    for uc in v["unresolved_conflicts"]:
        q_items.append(f"- {uc}")
    if v["fields"]["sale_type"]["value"] == "On Minimum Bid" and v["fields"]["seller_reserve"]["value"] is None:
        q_items.append("- Тип продажи `On Minimum Bid`, но числовой `Seller Reserve` не раскрыт.")
    if q_items:
        q_md = f"{CARD_QUESTIONS_START}\n" + "\n".join(q_items) + f"\n{CARD_QUESTIONS_END}"
    else:
        q_md = f"{CARD_QUESTIONS_START}\n{CARD_QUESTIONS_END}"

    pr_comment_lines = [
        HISTORY_COMMENT_MARKER,
        f"### Аукционная история (`{v['observed_at']}`)",
        "",
        f"- **Статус:** {st_str} | **Тип продажи:** `{f['sale_type']['value'] or 'Unknown'}` ({f['sale_type']['verification']})",
        f"- **Current Bid:** {cb_str} | **Buy Now:** {bn_str}",
        f"- **Seller Reserve:** {v['reserve_display']}",
        f"- **Ближайшие торги:** {v['live_display']['local']} / `{v['live_display']['gmt']}` (осталось: `{v['live_display']['countdown']}`)",
        f"- **Раундов в истории:** `{len(v['rounds'])}`",
    ]
    if v["is_baseline"]:
        pr_comment_lines.append("- **Изменения:** первичная проверка (установлен baseline).")
    elif v["changes"]:
        pr_comment_lines.append("- **Подтверждённые изменения:**")
        for ch in v["changes"]:
            pr_comment_lines.append(f"  - `{ch['label']}`: {ch['display']} ({', '.join(ch['sources'])})")
    else:
        pr_comment_lines.append("- **Изменения:** изменений нет.")
    if v["unresolved_conflicts"]:
        pr_comment_lines.append("- **Конфликты / открытые вопросы:** " + "; ".join(v["unresolved_conflicts"]))

    return {
        "summary": summary_md,
        "auction": "\n".join(auction_lines),
        "sources": "\n".join(src_lines),
        "questions": q_md,
        "pr_comment": "\n".join(pr_comment_lines) + "\n",
    }


def apply_card_updates(card_text: str, sections: dict[str, str], sold_confirmed: bool) -> str:
    """Idempotently update lot card Markdown and flip frontmatter status to sold when confirmed."""
    text = card_text.replace("\r\n", "\n")

    if sold_confirmed:
        def _flip_status(match: re.Match[str]) -> str:
            fm = match.group(1)
            if re.search(r"^status:\s*.*$", fm, re.M):
                fm = re.sub(r"^status:\s*.*$", "status: sold", fm, flags=re.M)
            else:
                fm = fm.rstrip() + "\nstatus: sold"
            return f"---\n{fm}\n---"
        text = CARD_FRONTMATTER_RE.sub(_flip_status, text, count=1)

    def _upsert_in_section(doc: str, heading: str, start_m: str, end_m: str, block: str) -> str:
        if start_m in doc and end_m in doc:
            pattern = re.escape(start_m) + r".*?" + re.escape(end_m)
            return re.sub(pattern, lambda _: block, doc, count=1, flags=re.S)
        # Find heading and append block right before the next `## ` heading (or EOF)
        h_pat = re.compile(rf"(^##\s+{re.escape(heading)}\s*$)(.*?)(?=^##\s+|\Z)", re.M | re.S)
        m = h_pat.search(doc)
        if not m:
            return doc.rstrip() + f"\n\n## {heading}\n\n{block}\n"
        head, body = m.group(1), m.group(2).rstrip()
        replacement = f"{head}{body}\n\n{block}\n\n" if body else f"{head}\n\n{block}\n\n"
        return doc[: m.start()] + replacement + doc[m.end():]

    text = _upsert_in_section(text, "Резюме", CARD_SUMMARY_START, CARD_SUMMARY_END, sections["summary"])
    text = _upsert_in_section(text, "Аукцион", CARD_AUCTION_START, CARD_AUCTION_END, sections["auction"])
    text = _upsert_in_section(text, "Смежные источники", CARD_SOURCES_START, CARD_SOURCES_END, sections["sources"])
    if sections["questions"].strip() != f"{CARD_QUESTIONS_START}\n{CARD_QUESTIONS_END}":
        text = _upsert_in_section(text, "Открытые вопросы", CARD_QUESTIONS_START, CARD_QUESTIONS_END, sections["questions"])
    return text.rstrip() + "\n"


def render_chat_summary(
    vehicles: list[dict[str, Any]],
    observed_utc: datetime,
    tz_offset_hours: int,
    tz_label: str,
) -> str:
    local_now = observed_utc.astimezone(timezone(timedelta(hours=tz_offset_hours)))
    active = [v for v in vehicles if not v["sold_confirmed"]]
    finished = [v for v in vehicles if v["sold_confirmed"]]

    active.sort(key=lambda v: (v["fields"]["live"]["value"] or "9999-99-99", v["lot_id"] or ""))

    lines = [
        f"### Сводка проверки истории — {local_now.strftime('%Y-%m-%d %H:%M')} ({tz_label}) / `{observed_utc.strftime('%Y-%m-%d %H:%M GMT')}`",
        "",
        f"Активных лотов: **{len(active)}** | Завершённых (`Sold`): **{len(finished)}**",
        "",
        "| Модель / год | Лот | Current Bid | Seller Reserve / тип | Buy Now | Timed / осталось | Live ({tz}) / осталось |".format(tz=tz_label),
        "|---|---|---|---|---|---|---|",
    ]
    for v in active:
        model_s = " ".join(str(x) for x in (v.get("year"), v.get("trim")) if x).strip() or v["vin"]
        lot_s = f"[{v['lot_id']}]({v['url']})" if v.get("url") else str(v.get("lot_id") or v["vin"])
        cb_s = _fmt_metric_cell(v["fields"]["current_bid"], short=True)
        bn_s = _fmt_metric_cell(v["fields"]["buy_now"], short=True)
        t_s = f"{v['timed_display']['local']} / {v['timed_display']['countdown']}" if v["fields"]["timed"]["value"] else "—"
        l_s = f"{v['live_display']['local']} (`{v['live_display']['gmt']}`) / {v['live_display']['countdown']}"
        lines.append(f"| {model_s} | {lot_s} | {cb_s} | {v['reserve_display']} | {bn_s} | {t_s} | {l_s} |")

    all_changes = [(v, ch) for v in vehicles for ch in v["changes"]]
    lines.append("")
    if all_changes:
        lines.append("**Новые подтверждённые изменения:**")
        lines.append("")
        lines.append("| Лот / VIN | Показатель | Было → стало | Момент обнаружения | Источники |")
        lines.append("|---|---|---|---|---|")
        for v, ch in all_changes:
            lines.append(f"| `{v['lot_id']}` / `{v['vin']}` | {ch['label']} | {ch['display']} | `{ch['detected_at']}` | {', '.join(ch['sources'])} |")
    elif all(v["is_baseline"] for v in vehicles):
        lines.append("Первичная проверка: сформирован baseline (новых изменений относительно прошлой базы нет).")
    else:
        lines.append("Изменений нет.")

    conflicts = [(v, c) for v in vehicles for c in v["unresolved_conflicts"]]
    if conflicts:
        lines.append("")
        lines.append("**Конфликты и открытые вопросы:**")
        for v, c in conflicts:
            lines.append(f"- `{v['lot_id']}` (`{v['vin']}`): {c}")
    return "\n".join(lines) + "\n"


def _map_history_status_to_public_auction_state(vrep: dict[str, Any]) -> str | None:
    if vrep.get("sold_confirmed"):
        return "sold"
    st = str((vrep.get("current_resolved") or {}).get("status") or "").strip().lower()
    if st in ("live", "timed"):
        return "live"
    if st in ("on approval", "result pending"):
        return "pending_result"
    if st in ("not sold", "unsold"):
        return "not_sold"
    if st == "sold":
        return "sold"
    if st in ("delisted", "canceled", "cancelled", "removed", "withdrawn"):
        return "delisted"
    if st in ("upcoming", "active", "listed", "relisted"):
        return "upcoming"
    return None


def cmd_build(args: argparse.Namespace) -> int:
    repo_root = Path(args.repo_root).resolve()
    registry_cfg = load_source_registry(repo_root)
    smap = source_map(registry_cfg)
    metrics_path = repo_root / "state" / "source_metrics.json"
    source_metrics = load_json_state(metrics_path, empty_source_metrics())

    discovered = discover_target_lots(repo_root, offline=args.offline)
    meta_by_vin: dict[str, dict[str, Any]] = {}
    meta_by_lot: dict[str, dict[str, Any]] = {}
    # Prefer non-final / higher-priority lot when multiple lots share a VIN
    prio_map = {"bidding": 0, "watching": 1, "new": 2, "rejected": 3}
    for lot in sorted(discovered, key=lambda x: (1 if x["auction_state"] in reg.FINAL_AUCTION_STATES else 0, prio_map.get(x["decision"], 9), x["lot_id"])):
        meta_by_lot[lot["lot_id"]] = lot
        if lot.get("vin") and str(lot["vin"]).upper() not in meta_by_vin:
            meta_by_vin[str(lot["vin"]).upper()] = lot

    all_records_by_vin: dict[str, list[dict[str, Any]]] = defaultdict(list)
    observed_candidates: list[datetime] = []
    for raw_arg in args.raw:
        payload = load_raw_observations(Path(raw_arg))
        dt_p = parse_iso_utc(payload.get("observed_at"))
        if dt_p:
            observed_candidates.append(dt_p)
        for rec in payload.get("records") or []:
            vin = str(rec.get("vin") or "").strip().upper()
            if not VIN_RE.match(vin):
                continue
            all_records_by_vin[vin].append(rec)

    observed_utc = max(observed_candidates) if observed_candidates else datetime.now(timezone.utc)
    observed_iso = observed_utc.replace(microsecond=0).isoformat().replace("+00:00", "Z")

    metrics_acc: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    vehicles_reports: list[dict[str, Any]] = []

    for vin in sorted(all_records_by_vin.keys()):
        recs = all_records_by_vin[vin]
        # Match by explicit lot_id from observations if present, else primary lot for this VIN
        rec_lids = [canonical_lot_id(r.get("lot_id"), r.get("auction")) for r in recs if r.get("lot_id")]
        matched_lid = next((lid for lid in rec_lids if lid in meta_by_lot), None)
        lmeta = meta_by_lot.get(matched_lid) if matched_lid else meta_by_vin.get(vin, {"vin": vin})
        prev_hist = lmeta.get("history")
        prev_vehicle = None
        if isinstance(prev_hist, dict) and prev_hist:
            prev_vehicle = dict(prev_hist)
            prev_vehicle["rounds"] = list(prev_hist.get("rounds") or []) + list(lmeta.get("external_history_rounds") or [])

        vrep = _build_vehicle_report(
            vin=vin,
            records=recs,
            lot_meta=lmeta,
            prev_vehicle=prev_vehicle,
            registry=registry_cfg,
            smap=smap,
            observed_utc=observed_utc,
            tz_offset_hours=args.tz_offset,
            tz_label=args.tz_label,
            metrics_acc=metrics_acc,
        )
        vrep["incoming_public_auction_state"] = _map_history_status_to_public_auction_state(vrep)
        vehicles_reports.append(vrep)

    # Merge metrics deltas into source_metrics.json
    src_m = source_metrics.setdefault("sources", {})
    for sid, deltas in metrics_acc.items():
        cur_m = src_m.setdefault(sid, {
            "data_found": 0,
            "no_records": 0,
            "env_unavailable": 0,
            "challenge_unavailable": 0,
            "other_unavailable": 0,
            "field_observations": 0,
            "matches_resolved": 0,
            "outliers": 0,
            "conflicts": 0,
            "guard_triggers": 0,
        })
        for k, v in deltas.items():
            cur_m[k] = int(cur_m.get(k, 0)) + int(v)
    source_metrics["updated_at"] = observed_iso

    if args.write_state:
        save_json_state(metrics_path, source_metrics)

    chat_md = render_chat_summary(vehicles_reports, observed_utc, args.tz_offset, args.tz_label)
    report = {
        "schema_version": 2,
        "observed_at": observed_iso,
        "state_written": bool(args.write_state),
        "vehicles_count": len(vehicles_reports),
        "vehicles": vehicles_reports,
        "metrics_deltas": {k: dict(v) for k, v in metrics_acc.items()},
        "chat_summary_md": chat_md,
    }
    text = json.dumps(report, ensure_ascii=False, indent=2) + "\n"
    if args.out:
        Path(args.out).parent.mkdir(parents=True, exist_ok=True)
        Path(args.out).write_text(text, encoding="utf-8", newline="\n")
    else:
        print(text, end="")
    return EXIT_OK


# ---------------------------------------------------------------------------
# Subcommand: publish (Pure SSOT main updates: registry/lots + registry/vehicles)
# ---------------------------------------------------------------------------

def cmd_publish(args: argparse.Namespace) -> int:
    repo_root = Path(args.repo_root).resolve()
    report = json.loads(Path(args.report).read_text(encoding="utf-8"))
    v_reports = report.get("vehicles") or []
    observed_at = str(report.get("observed_at") or utc_now_iso())
    dry_run = bool(args.dry_run)

    vehicles = reg.load_all_vehicles(repo_root)
    lots = reg.load_all_lots(repo_root)
    lots_by_vin: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for lobj in lots.values():
        lots_by_vin[str(lobj["vin"]).upper()].append(lobj)

    updates: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []

    for v in v_reports:
        vin = str(v.get("vin") or "").upper()
        lid = v.get("lot_id")
        target_lot = lots.get(lid) if lid in lots else None
        if target_lot is None and vin in lots_by_vin:
            # Pick most recent active lot of this VIN
            cand = sorted(lots_by_vin[vin], key=lambda x: str(x.get("last_seen_at") or ""), reverse=True)
            target_lot = cand[0] if cand else None
        if target_lot is None:
            skipped.append({"vin": vin, "lot_id": lid, "reason": "lot_not_in_registry"})
            continue

        lid_real = target_lot["lot_id"]
        incoming_state = (
            v["incoming_public_auction_state"]
            if "incoming_public_auction_state" in v
            else _map_history_status_to_public_auction_state(v)
        )
        incoming_live = (v.get("current_resolved") or {}).get("live_at_gmt")
        preview_lot = {
            "auction_state": target_lot.get("auction_state"),
            "decision": target_lot.get("decision"),
            "counteroffer_usd": target_lot.get("counteroffer_usd"),
            "listing": target_lot.get("listing"),
            "history": target_lot.get("history"),
        }
        state_res = reg.apply_public_auction_state(
            preview_lot,
            incoming_state,
            observed_at=observed_at,
            incoming_event_gmt=incoming_live,
        )

        # Partition rounds: lot's own rounds vs external archival rounds (not in registry/lots/)
        lot_rounds: list[dict[str, Any]] = []
        ext_rounds: list[dict[str, Any]] = []
        for rd in (v.get("rounds") or []):
            rlid = rd.get("lot_id")
            if not rlid or rlid == lid_real:
                lot_rounds.append(rd)
            elif rlid not in lots:
                ext_rounds.append(rd)

        updates.append({
            "lot_id": lid_real,
            "vin": vin,
            "old_auction_state": state_res["old_auction_state"],
            "new_auction_state": state_res["new_auction_state"],
            "cleared_counteroffer_usd": state_res["cleared_counteroffer_usd"],
            "decision": target_lot.get("decision"),
            "lot_rounds_count": len(lot_rounds),
            "external_rounds_count": len(ext_rounds),
            "_target_lot": target_lot,
            "_vrep": v,
            "_incoming_state": incoming_state,
            "_incoming_live": incoming_live,
            "_lot_rounds": lot_rounds,
            "_ext_rounds": ext_rounds,
        })

    commit_subject = f"History check {observed_at}: {len(updates)} lots"
    commit_body = f"Updated lots: {len(updates)}, skipped: {len(skipped)}" if (updates or skipped) else ""

    if dry_run:
        preview = {
            "dry_run": True,
            "observed_at": observed_at,
            "updates": [{k: val for k, val in u.items() if not k.startswith("_")} for u in updates],
            "skipped": skipped,
            "modified_files": [],
            "commit_subject": commit_subject,
            "commit_body": commit_body,
        }
        text = json.dumps(preview, ensure_ascii=False, indent=2) + "\n"
        if getattr(args, "out", None):
            out_p = Path(args.out)
            out_p.parent.mkdir(parents=True, exist_ok=True)
            out_p.write_text(text, encoding="utf-8", newline="\n")
        print(text, end="")
        return EXIT_OK

    registry_cfg = load_source_registry(repo_root)
    smap = source_map(registry_cfg)
    registry_order = [str(s["id"]) for s in (registry_cfg.get("sources") or [])]

    modified_files: set[str] = set()
    affected_vins: set[str] = set()
    for u in updates:
        lot = u["_target_lot"]
        vrep = u["_vrep"]
        vin = u["vin"]
        prev_hist = lot.get("history") if isinstance(lot.get("history"), dict) else {}

        # Apply public auction_state transition + counteroffer_usd invariant via single core gatekeeper
        reg.apply_public_auction_state(
            lot,
            u["_incoming_state"],
            observed_at=observed_at,
            incoming_event_gmt=u["_incoming_live"],
        )
        eff_iaai_id = str(vrep["iaai_item_id"]) if vrep.get("iaai_item_id") else prev_hist.get("iaai_item_id")
        raw_cov = vrep.get("coverage") or {}
        merged_cov = dict(prev_hist.get("coverage") or {})
        for k, c in raw_cov.items():
            merged_cov[k] = c.get("coverage") if isinstance(c, dict) else c
        history_sources = build_history_sources(
            raw_cov,
            lot,
            vehicles.get(vin),
            smap,
            registry_order,
            existing_sources=prev_hist.get("sources"),
            iaai_item_id=eff_iaai_id,
        )
        lot["history"] = {
            "iaai_item_id": eff_iaai_id,
            "last_checked_at": observed_at,
            "sold_confirmed": bool(vrep.get("sold_confirmed")),
            "latest_status": (vrep.get("current_resolved") or {}).get("status"),
            "sale_type": (vrep.get("current_resolved") or {}).get("sale_type"),
            "seller_reserve_usd": (vrep.get("current_resolved") or {}).get("seller_reserve_usd"),
            "last_known_seller_reserve": vrep.get("last_known_seller_reserve"),
            "current_resolved": vrep.get("current_resolved"),
            "rounds": u["_lot_rounds"],
            "unresolved_conflicts": vrep.get("unresolved_conflicts") or [],
            "sources": history_sources,
            "coverage": merged_cov,
        }
        lpath = reg.lot_card_path(repo_root, str(lot["line"]), str(lot["lot_id"]))
        old_l = lpath.read_text(encoding="utf-8") if lpath.exists() else None
        reg.save_lot_card(repo_root, lot, vehicles.get(vin), sibling_lots=lots_by_vin.get(vin, []))
        if lpath.exists() and lpath.read_text(encoding="utf-8") != old_l:
            modified_files.add(lpath.relative_to(repo_root).as_posix())

        if vin in vehicles:
            vobj = vehicles[vin]
            if u["_ext_rounds"]:
                # Deduplicate external archival rounds by (lot_id, date_iso, stage)
                merged_ext: dict[tuple[str, str, str], dict[str, Any]] = {}
                for er in (vobj.get("external_history_rounds") or []) + u["_ext_rounds"]:
                    k = (str(er.get("lot_id") or ""), str(er.get("date_iso") or ""), str(er.get("stage") or "Auction"))
                    merged_ext[k] = er
                vobj["external_history_rounds"] = [merged_ext[k] for k in sorted(merged_ext.keys(), key=lambda x: (x[1] or "9999-99-99", x[2], x[0]))]
            affected_vins.add(vin)

    for vin in sorted(affected_vins):
        vobj = vehicles[vin]
        vpath = reg.vehicle_card_path(repo_root, str(vobj["line"]), vin)
        old_v = vpath.read_text(encoding="utf-8") if vpath.exists() else None
        reg.save_vehicle_card(repo_root, vobj, lots_by_vin.get(vin, []))
        if vpath.exists() and vpath.read_text(encoding="utf-8") != old_v:
            modified_files.add(vpath.relative_to(repo_root).as_posix())

    # Persist source_metrics if deltas weren't written during build
    metrics_path = repo_root / "state" / "source_metrics.json"
    if not report.get("state_written") and report.get("metrics_deltas"):
        old_m = metrics_path.read_text(encoding="utf-8") if metrics_path.exists() else None
        sm = load_json_state(metrics_path, empty_source_metrics())
        src_m = sm.setdefault("sources", {})
        for sid, deltas in (report.get("metrics_deltas") or {}).items():
            cur_m = src_m.setdefault(sid, {
                "data_found": 0, "no_records": 0, "env_unavailable": 0,
                "challenge_unavailable": 0, "other_unavailable": 0,
                "field_observations": 0, "matches_resolved": 0,
                "outliers": 0, "conflicts": 0, "guard_triggers": 0,
            })
            for k, val in deltas.items():
                cur_m[k] = int(cur_m.get(k, 0)) + int(val)
        sm["updated_at"] = observed_at
        save_json_state(metrics_path, sm)
        if metrics_path.exists() and metrics_path.read_text(encoding="utf-8") != old_m:
            modified_files.add(metrics_path.relative_to(repo_root).as_posix())

    out_payload = {
        "published": True,
        "observed_at": observed_at,
        "updated_count": len(updates),
        "updates": [{k: val for k, val in u.items() if not k.startswith("_")} for u in updates],
        "skipped": skipped,
        "modified_files": sorted(modified_files),
        "commit_subject": commit_subject,
        "commit_body": commit_body,
    }
    text = json.dumps(out_payload, ensure_ascii=False, indent=2) + "\n"
    if getattr(args, "out", None):
        out_p = Path(args.out)
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(text, encoding="utf-8", newline="\n")
    print(text, end="")
    return EXIT_OK


# ---------------------------------------------------------------------------
# Subcommand: rank-sources & audit
# ---------------------------------------------------------------------------

def cmd_rank_sources(args: argparse.Namespace) -> int:
    repo_root = Path(args.repo_root).resolve()
    registry = load_source_registry(repo_root)
    metrics_data = load_json_state(repo_root / "state" / "source_metrics.json", empty_source_metrics())
    m_sources = metrics_data.get("sources") or {}
    env = args.env

    rows = []
    for src in registry.get("sources", []):
        sid = src["id"]
        w = src.get("weights") or {}
        avg_w = sum(float(v) for v in w.values()) / max(1, len(w))
        max_w = max((float(v) for v in w.values()), default=0.0)
        env_st = ((src.get("access") or {}).get("env_prereq") or {}).get(env, "unknown")
        ms = m_sources.get(sid) or {}
        obs = int(ms.get("field_observations", 0))
        hits = int(ms.get("matches_resolved", 0))
        acc_str = f"{round(100 * hits / obs)}%" if obs else "—"
        rows.append((max_w, avg_w, sid, src["name"], src["group"], env_st, w, obs, acc_str, int(ms.get("outliers", 0)), int(ms.get("guard_triggers", 0))))

    rows.sort(key=lambda r: (-r[0], -r[1], r[2]))
    print(f"| # | Источник | Группа | {env} | Max | Avg | CB | BN | Res | Type | Time | Final | Hist | Obs | Acc | Outliers | Guards |")
    print("|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|")
    for i, (max_w, avg_w, sid, name, grp, env_st, w, obs, acc, outl, grd) in enumerate(rows, 1):
        print(
            f"| {i} | `{sid}` ({name}) | {grp} | `{env_st}` | {max_w:.2f} | {avg_w:.2f} | "
            f"{w.get('current_bid',0):.2f} | {w.get('buy_now',0):.2f} | {w.get('seller_reserve',0):.2f} | "
            f"{w.get('sale_type',0):.2f} | {w.get('event_time',0):.2f} | {w.get('final_bid_and_status',0):.2f} | "
            f"{w.get('rounds_history',0):.2f} | {obs} | {acc} | {outl} | {grd} |"
        )
    return EXIT_OK


def cmd_audit(args: argparse.Namespace) -> int:
    repo_root = Path(args.repo_root).resolve()
    errors: list[str] = []
    warnings: list[str] = []

    try:
        registry = load_source_registry(repo_root)
    except Exception as e:
        print(json.dumps({"status": "error", "errors": [str(e)]}, ensure_ascii=False, indent=2))
        return EXIT_AUDIT_FAIL

    metrics = registry.get("metrics") or []
    sources = registry.get("sources") or []
    seen_ids: set[str] = set()
    for s in sources:
        sid = s.get("id")
        if not sid:
            errors.append("Source entry missing 'id'.")
            continue
        if sid in seen_ids:
            errors.append(f"Duplicate source id: {sid}")
        seen_ids.add(sid)
        w = s.get("weights") or {}
        if set(w.keys()) != set(metrics):
            errors.append(f"Source {sid}: weight keys {sorted(w.keys())} != metrics {sorted(metrics)}")
        for mk, mv in w.items():
            if not (0.0 <= float(mv) <= 1.0):
                errors.append(f"Source {sid}: weight {mk}={mv} out of [0, 1]")
        if not (s.get("access") or {}).get("env_prereq"):
            errors.append(f"Source {sid}: missing access.env_prereq")

    p = repo_root / "state" / "source_metrics.json"
    if p.exists():
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
            if d.get("schema_version") != 1:
                errors.append(f"state/source_metrics.json: unsupported schema_version={d.get('schema_version')}")
        except Exception as e:
            errors.append(f"state/source_metrics.json: invalid JSON ({e})")
    else:
        warnings.append("state/source_metrics.json not initialized yet.")

    out = {
        "status": "ok" if not errors else "error",
        "sources_count": len(sources),
        "metrics_count": len(metrics),
        "errors_count": len(errors),
        "warnings_count": len(warnings),
        "errors": errors,
        "warnings": warnings,
    }
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return EXIT_OK if not errors else EXIT_AUDIT_FAIL


# ---------------------------------------------------------------------------
# CLI Entrypoint
# ---------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Auctioneer deterministic history CLI.")
    p.add_argument("--repo-root", default=str(REPO_ROOT_DEFAULT), help="Repository root path")
    sub = p.add_subparsers(dest="command", required=True)

    p_plan = sub.add_parser("plan", help="Plan domain-grouped history checks for active lots in registry/")
    p_plan.add_argument("--env", default="local_browser", choices=["local_browser", "cloud_browser", "http_direct"])
    p_plan.add_argument("--mode", default="baseline", choices=["baseline", "recheck", "calibration"])
    p_plan.add_argument("--decision", default=None, help="Filter by decision(s), e.g. bidding,watching")
    p_plan.add_argument("--only-unverified", action="store_true")
    p_plan.add_argument("--search", default=None)
    p_plan.add_argument("--lots", default=None, help="Comma/space-separated lot_ids or VINs (overrides sold/rejected filter)")
    p_plan.add_argument("--upcoming-hours", type=float, default=None)
    p_plan.add_argument("--offline", action="store_true", help="Kept for CLI compatibility")
    p_plan.add_argument("--now", default=None, help="Override UTC ISO timestamp for deterministic planning")
    p_plan.add_argument("--out", default=None)
    p_plan.set_defaults(func=cmd_plan)

    p_http = sub.add_parser("fetch-http", help="Fetch HTTP SSR sources directly without browser")
    p_http.add_argument("--plan", required=True)
    p_http.add_argument("--out", default=None)
    p_http.set_defaults(func=cmd_fetch_http)

    p_build = sub.add_parser("build", help="Normalize, resolve with weights/guards, diff baseline")
    p_build.add_argument("--raw", action="append", required=True, help="Raw JSON or compact TSV file (repeatable)")
    p_build.add_argument("--write-state", action="store_true", help="Write state/source_metrics.json")
    p_build.add_argument("--offline", action="store_true")
    p_build.add_argument("--tz-offset", type=int, default=4, help="Human summary timezone offset in hours (default +4)")
    p_build.add_argument("--tz-label", default="Asia/Tbilisi")
    p_build.add_argument("--out", default=None)
    p_build.set_defaults(func=cmd_build)

    p_pub = sub.add_parser("publish", help="Update registry/lots + registry/vehicles + state/source_metrics.json locally")
    p_pub.add_argument("--report", required=True)
    p_pub.add_argument("--dry-run", action="store_true")
    p_pub.add_argument("--out", default=None, help="Optional JSON report output path (consumable by git_sync.py publish --zone core --from-report)")
    p_pub.set_defaults(func=cmd_publish)

    p_rank = sub.add_parser("rank-sources", help="Show ranked table of all sources")
    p_rank.add_argument("--env", default="local_browser", choices=["local_browser", "cloud_browser", "http_direct"])
    p_rank.set_defaults(func=cmd_rank_sources)

    p_aud = sub.add_parser("audit", help="Validate rules/history_sources.yaml and state/source_metrics.json")
    p_aud.add_argument("--offline", action="store_true")
    p_aud.set_defaults(func=cmd_audit)

    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())
