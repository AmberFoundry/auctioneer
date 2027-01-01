#!/usr/bin/env python3
"""SSOT Registry core, hypothesis lifecycle, and owner decisions CLI (`core` zone).

Entities (strict 3NF separation in main):
  - Searches (hypotheses): searches/<id>.yaml (status: draft | active | suspended | retired)
  - Vehicles (static VIN): registry/vehicles/<line>/<VIN>.md
  - Lots (auction listings): registry/lots/<line>/<lot_id>.md (foreign key: vin)
  - Board JSON projection lives in `tools/board.py` (zone: `board`, see BOARD.md / docs/CONTRACT.md).

Subcommands:
  list-searches   List all searches and their lifecycle statuses.
  sync-vehicles   Synchronize auto-generated ## Лоты tables in registry/vehicles/ from registry/lots/.
  decide          Record owner decision and/or participant auction_state on lot(s).
  apply-batch     Atomically validate and apply JSON batch of owner decisions (for CI/UI).
  vehicle-set     Owner override/update of static vehicle passport facts (source=owner).
  reconcile       Report lots out of current search criteria or under suspended searches.
  audit           Validate searches, vehicles, lots, foreign keys, and enum invariants.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import struct
import sys
import urllib.parse
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT_DEFAULT = SCRIPT_DIR.parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from mini_yaml import dump_yaml, load_yaml_file, load_yaml_text  # noqa: E402
import domain_rules  # noqa: E402

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_AUDIT_FAIL = 5

SCHEMA_VERSION = 3

VIN_RE = re.compile(r"^[A-HJ-NPR-Z0-9]{17}$")
LOT_ID_RE = re.compile(r"^[01]-\d+$")
FRONTMATTER_RE = re.compile(r"^---\r?\n(.*?)\r?\n---\r?\n?", re.S)
NOTES_SECTION_RE = re.compile(r"(^## Заметки\b.*)", re.M | re.S)
MFG_DATE_MM_YYYY_RE = re.compile(r"^\s*(\d{1,2})\s*[/.\-]\s*(20\d{2})\s*$")
MFG_DATE_MM_YY_RE = re.compile(r"^\s*(\d{1,2})\s*[/.\-]\s*(\d{2})\s*$")
MFG_DATE_YYYY_MM_RE = re.compile(r"^\s*(20\d{2})\s*[/.\-]\s*(\d{1,2})\s*$")
MFG_DATE_YEAR_ONLY_RE = re.compile(r"^\s*(20\d{2})\s*$")
GMT_DATETIME_RE = re.compile(
    r"^\s*(\d{4}-\d{2}-\d{2})(?:[ T](\d{1,2}):(\d{2})(?::(\d{2}))?(?:\s*(?:Z|GMT|UTC|\+00:00))?)?\s*$",
    re.I,
)

ALLOWED_THUMB_HOSTS = ("vis.iaai.com", "cs.copart.com", "vinscan.ge")
LOCAL_THUMB_RE = re.compile(r"^thumbs/[01]-\d+\.webp$")
LOCAL_THUMB_FILE_RE = re.compile(r"^[01]-\d+\.webp$")
MAX_LOCAL_THUMB_BYTES = 100_000
MAX_LOCAL_THUMB_WIDTH = 400
MEDIA_SOURCES = ("vinscan", "bid_rider", "local_webp")
SELLER_STATUSES = ("insurer", "likely_insurance", "non_insurer", "unverified")

# Public runtime metadata keys attached to loaded vehicle/lot dicts by `load_all_vehicles` / `load_all_lots`
# (part of the Core -> Board public API contract; tested in `tests/test_board_contract.py`).
CARD_METADATA_KEYS = ("_path", "_notes")

SEARCH_STATUSES = ("draft", "active", "suspended", "retired")
DECISIONS = ("new", "watching", "bidding", "rejected")
PUBLIC_AUCTION_STATES = ("upcoming", "live", "pending_result", "not_sold", "sold", "delisted")
PARTICIPANT_AUCTION_STATES = ("counteroffer", "refused", "won")
AUCTION_STATES = PUBLIC_AUCTION_STATES + PARTICIPANT_AUCTION_STATES
FINAL_AUCTION_STATES = ("sold", "won", "delisted")

ALLOWED_DECISION_TRANSITIONS: dict[str, set[str]] = {
    "new": {"new", "watching", "bidding", "rejected"},
    "watching": {"watching", "bidding", "rejected", "new"},
    "bidding": {"bidding", "watching", "rejected"},
    "rejected": {"rejected", "watching", "bidding", "new"},
}

VEHICLE_SOURCE_RANK: dict[str, int] = {
    "none": 0,
    "unknown": 0,
    "vin_rules_low": 10,
    "vpic": 20,
    "vin_rules_medium": 30,
    "vin_rules_high": 40,
    "triage_visual": 50,
    "door_sticker": 60,
    "window_sticker": 70,
    "owner": 80,
}
VEHICLE_VALID_SOURCES = tuple(k for k, v in VEHICLE_SOURCE_RANK.items() if v > 0)
VEHICLE_ACTORS = ("monitor", "triage", "scoring", "owner")
VEHICLE_EVIDENCE_REQUIRED_SOURCES = frozenset({"triage_visual", "door_sticker", "window_sticker"})
VEHICLE_TRACKED_PROVENANCE_FIELDS = ("trim", "manufacture_year", "engine", "body", "drive", "confirmed_packages")

_DECODE_AND_HIGHER_SOURCES = frozenset(VEHICLE_VALID_SOURCES)
VEHICLE_FIELD_ALLOWED_SOURCES: dict[str, frozenset[str]] = {
    "trim": _DECODE_AND_HIGHER_SOURCES,
    "engine": _DECODE_AND_HIGHER_SOURCES,
    "body": _DECODE_AND_HIGHER_SOURCES,
    "drive": _DECODE_AND_HIGHER_SOURCES,
    "manufacture_year": frozenset({"door_sticker", "window_sticker", "owner"}),
    "manufacture_date_raw": frozenset({"door_sticker", "window_sticker", "owner"}),
    "confirmed_packages": frozenset({"window_sticker", "owner"}),
    "window_sticker_source": frozenset({"window_sticker", "owner"}),
}
VEHICLE_ACTOR_ALLOWED_SOURCES: dict[str, frozenset[str]] = {
    "monitor": frozenset({"vin_rules_low", "vpic", "vin_rules_medium", "vin_rules_high"}),
    "triage": frozenset({"triage_visual", "door_sticker"}),
    "scoring": frozenset({"triage_visual", "door_sticker", "window_sticker"}),
    "owner": frozenset({"owner"}),
}

FORBIDDEN_LISTING_OQ_SUBSTRS = (
    "Неизвестный/низкоуверенный код VIN",
    "Фактический год выпуска ",
)

VEHICLE_ROOT_KEYS_V3 = frozenset({
    "schema_version", "entity", "vin", "line", "vehicle", "provenance", "external_history_rounds",
})
VEHICLE_BLOCK_KEYS_V3 = frozenset({
    "make", "model", "year", "manufacture_year", "manufacture_date_raw",
    "trim", "engine", "body", "drive", "confirmed_packages", "window_sticker_source", "first_seen_at",
})
PROVENANCE_ENTRY_KEYS_V3 = frozenset({"source", "actor", "lot_id", "verified_at", "evidence"})
LOT_ROOT_KEYS_V3 = frozenset({
    "schema_version", "entity", "lot_id", "vin", "line", "platform", "url",
    "first_seen_at", "last_seen_at", "first_snapshot",
    "auction_state", "decision", "decision_reason", "decision_at", "v_limit_usd", "counteroffer_usd",
    "listing", "media", "history", "repair", "value",
})
LISTING_KEYS_V3 = frozenset({
    "mileage_k", "mileage_conf", "odometer_status",
    "seller", "seller_approved", "seller_status",
    "sale_doc", "export_ok", "location",
    "damage", "secondary_damage", "secondary_checked",
    "vehicle_status", "airbags", "keys",
    "est_min_usd", "est_max_usd", "auction_start_gmt",
    "current_bid_usd", "buy_now_usd", "open_questions",
})
MEDIA_KEYS_V3 = frozenset({"thumb_url", "thumb_fallback_url", "source", "resolved_at"})


# ---------------------------------------------------------------------------
# Basic helpers
# ---------------------------------------------------------------------------

def utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def fmt_usd(val: int | float | None) -> str:
    if val is None:
        return "—"
    iv = int(round(float(val)))
    sign = "-" if iv < 0 else ""
    return f"{sign}${abs(iv):,}"


def fmt_signed_usd(val: int | float | None) -> str:
    if val is None:
        return "—"
    iv = int(round(float(val)))
    sign = "+" if iv > 0 else ("-" if iv < 0 else "")
    return f"{sign}${abs(iv):,}"


def vehicle_card_path(repo_root: Path, line: str, vin: str) -> Path:
    return repo_root / "registry" / "vehicles" / line / f"{vin.upper()}.md"


def lot_card_path(repo_root: Path, line: str, lot_id: str) -> Path:
    return repo_root / "registry" / "lots" / line / f"{lot_id}.md"


def resolve_model_rules_path(repo_root: Path, raw_ref: str) -> Path:
    ref = Path(raw_ref)
    candidate = ref if ref.is_absolute() else (repo_root / ref)
    if candidate.suffix == ".md":
        yaml_sibling = candidate.with_suffix(".yaml")
        if yaml_sibling.exists():
            return yaml_sibling
    return candidate


def load_scoring_config(repo_root: Path) -> dict[str, Any]:
    """Load rules/scoring.yaml for derived projections (returns empty dict if absent)."""
    path = repo_root / "rules" / "scoring.yaml"
    if not path.exists():
        return {}
    cfg = load_yaml_file(path)
    return cfg if isinstance(cfg, dict) else {}


def is_webp_bytes(data: bytes) -> bool:
    """Return True iff `data` begins with a valid RIFF/WEBP container header."""
    return len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP"


def read_webp_dimensions(data: bytes) -> tuple[int, int] | None:
    """Parse `(width, height)` from a RIFF/WEBP VP8, VP8L, or VP8X bitstream header."""
    if not is_webp_bytes(data) or len(data) < 30:
        return None
    chunk = data[12:16]
    if chunk == b"VP8X":
        width = 1 + int.from_bytes(data[24:27], "little")
        height = 1 + int.from_bytes(data[27:30], "little")
        return (width, height) if width > 0 and height > 0 else None
    if chunk == b"VP8L":
        if data[20] != 0x2F:
            return None
        bits = struct.unpack("<I", data[21:25])[0]
        width = (bits & 0x3FFF) + 1
        height = ((bits >> 14) & 0x3FFF) + 1
        return (width, height) if width > 0 and height > 0 else None
    if chunk == b"VP8 ":
        if data[23:26] != b"\x9d\x01\x2a":
            return None
        width = struct.unpack("<H", data[26:28])[0] & 0x3FFF
        height = struct.unpack("<H", data[28:30])[0] & 0x3FFF
        return (width, height) if width > 0 and height > 0 else None
    return None


def _validate_local_webp_bytes(raw: bytes, rel_doc: str) -> str | None:
    if not raw:
        return f"local thumbnail file is empty: `{rel_doc}`"
    if len(raw) > MAX_LOCAL_THUMB_BYTES:
        return (
            f"local thumbnail exceeds {MAX_LOCAL_THUMB_BYTES} bytes "
            f"({len(raw)} bytes): `{rel_doc}`"
        )
    if not is_webp_bytes(raw):
        return f"local thumbnail is not valid WebP bytes: `{rel_doc}`"
    dims = read_webp_dimensions(raw)
    if dims is None:
        return f"local thumbnail has unreadable WebP dimensions: `{rel_doc}`"
    if dims[0] > MAX_LOCAL_THUMB_WIDTH:
        return (
            f"local thumbnail width {dims[0]}px exceeds {MAX_LOCAL_THUMB_WIDTH}px limit: `{rel_doc}`"
        )
    return None


def validate_thumb_ref(
    ref: Any,
    *,
    repo_root: Path | None = None,
    check_local_exists: bool = False,
    expected_lot_id: str | None = None,
    check_local_webp: bool = False,
) -> str | None:
    """Validate a `thumb_url` or `thumb_fallback_url` reference. Returns None if valid."""
    if ref is None:
        return None
    if not isinstance(ref, str) or not ref.strip():
        return f"invalid thumbnail reference `{ref!r}`"
    s = ref.strip()
    if s != ref or any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in s):
        return f"thumbnail reference contains whitespace or control chars: `{ref!r}`"

    if s.startswith("https://"):
        parsed = urllib.parse.urlparse(s)
        host = (parsed.hostname or "").lower()
        if host not in ALLOWED_THUMB_HOSTS:
            return f"disallowed thumbnail host `{host}` (allowed: {', '.join(ALLOWED_THUMB_HOSTS)})"
        if not parsed.path or parsed.path == "/":
            return f"thumbnail URL missing path: `{s}`"
        if expected_lot_id:
            if expected_lot_id.startswith("0-") and host == "cs.copart.com":
                return f"thumbnail host `{host}` mismatches IAAI lot_id `{expected_lot_id}`"
            if expected_lot_id.startswith("1-") and host == "vis.iaai.com":
                return f"thumbnail host `{host}` mismatches Copart lot_id `{expected_lot_id}`"
        return None

    if LOCAL_THUMB_RE.fullmatch(s):
        if expected_lot_id and s != f"thumbs/{expected_lot_id}.webp":
            return f"local thumbnail `{s}` does not match lot_id `{expected_lot_id}`"
        if check_local_exists and repo_root is not None:
            local_file = repo_root / "docs" / s
            if not local_file.is_file():
                return f"local thumbnail file missing: `docs/{s}`"
            if check_local_webp:
                w_err = _validate_local_webp_bytes(local_file.read_bytes(), f"docs/{s}")
                if w_err:
                    return w_err
        return None

    return (
        f"invalid thumbnail reference `{s}` "
        f"(expected https:// on {', '.join(ALLOWED_THUMB_HOSTS)} or `thumbs/<lot_id>.webp`)"
    )


def validate_lot_media(
    media: Any,
    *,
    lot_id: str | None = None,
    repo_root: Path | None = None,
    check_local_exists: bool = False,
    check_local_webp: bool = False,
) -> list[str]:
    """Validate a lot `media` block against schema, allowlist, source, and lot_id invariants."""
    if media is None:
        return []
    if not isinstance(media, dict):
        return ["`media` must be a mapping or null"]

    errors: list[str] = []
    extra = sorted(set(media.keys()) - MEDIA_KEYS_V3)
    if extra:
        errors.append(f"unexpected media key(s): {extra}")
    missing = sorted(MEDIA_KEYS_V3 - set(media.keys()))
    if missing:
        errors.append(f"missing required media key(s): {missing}")

    tu = media.get("thumb_url")
    tf = media.get("thumb_fallback_url")
    msrc = media.get("source")
    resolved_at = media.get("resolved_at")

    if msrc is not None and msrc not in MEDIA_SOURCES:
        errors.append(f"media.source invalid: `{msrc}` (allowed: {MEDIA_SOURCES})")

    for fld, val in (("thumb_url", tu), ("thumb_fallback_url", tf)):
        err = validate_thumb_ref(
            val,
            repo_root=repo_root,
            check_local_exists=check_local_exists,
            expected_lot_id=lot_id,
            check_local_webp=check_local_webp,
        )
        if err:
            errors.append(f"media.{fld}: {err}")

    if resolved_at is not None:
        parsed_ra = parse_gmt_datetime(resolved_at) if isinstance(resolved_at, str) else None
        if parsed_ra is None or not parsed_ra[1]:
            errors.append(f"media.resolved_at must be a valid ISO-8601 UTC timestamp, got `{resolved_at!r}`")

    if tu is None:
        if any(x is not None for x in (tf, msrc, resolved_at)):
            errors.append("media.thumb_url is null while thumb_fallback_url/source/resolved_at is set")
    else:
        if msrc is None:
            errors.append("media.source is required when media.thumb_url is set")
        if resolved_at is None:
            errors.append("media.resolved_at is required when media.thumb_url is set")
        if msrc == "local_webp":
            if not (isinstance(tu, str) and tu.startswith("thumbs/")):
                errors.append("media.source=`local_webp` requires local `thumbs/<lot_id>.webp` thumb_url")
            if tf is not None:
                errors.append("media.source=`local_webp` requires media.thumb_fallback_url to be null")
        elif msrc in ("vinscan", "bid_rider"):
            if not (isinstance(tu, str) and tu.startswith("https://")):
                errors.append(f"media.source=`{msrc}` requires https:// media.thumb_url")

    return errors


def audit_local_thumbs_dir(
    repo_root: Path,
    referenced_local_thumbs: set[str],
    *,
    check_webp_bytes: bool = True,
) -> tuple[list[str], list[str]]:
    """Audit `docs/thumbs/` for non-WebP/stray files, corrupt/oversized files, and orphans."""
    errors: list[str] = []
    warnings: list[str] = []
    thumbs_dir = repo_root / "docs" / "thumbs"
    if not thumbs_dir.exists():
        return errors, warnings

    for p in sorted(thumbs_dir.iterdir()):
        rel_doc = f"docs/thumbs/{p.name}"
        if not p.is_file():
            errors.append(f"Forbidden non-file entry in docs/thumbs/: `{rel_doc}`")
            continue
        if not LOCAL_THUMB_FILE_RE.fullmatch(p.name):
            errors.append(
                f"Forbidden non-thumbnail file in docs/thumbs/: `{rel_doc}` "
                f"(expected `<lot_id>.webp` matching `^[01]-\\d+\\.webp$`)"
            )
            continue
        if check_webp_bytes:
            w_err = _validate_local_webp_bytes(p.read_bytes(), rel_doc)
            if w_err:
                errors.append(w_err)
        rel_t = f"thumbs/{p.name}"
        if rel_t not in referenced_local_thumbs:
            warnings.append(f"Orphan local thumbnail not referenced by any lot: docs/{rel_t}")
    return errors, warnings


def apply_lot_media(
    lot_data: dict[str, Any],
    *,
    thumb_url: str | None,
    thumb_fallback_url: str | None = None,
    source: str | None = None,
    resolved_at: str | None = None,
    repo_root: Path | None = None,
    check_local_exists: bool = False,
    check_local_webp: bool = False,
) -> bool:
    """Fail-closed Single Writer gatekeeper for `lot.media`.

    Validates all schema/allowlist/lot_id invariants before mutating `lot_data`.
    Preserves `resolved_at` and returns False when `(thumb_url, thumb_fallback_url, source)`
    is unchanged (idempotent updates without noisy timestamp churn).
    """
    lot_id = str(lot_data.get("lot_id") or "") or None
    if thumb_url is None and thumb_fallback_url is None and source is None and resolved_at is None:
        if lot_data.get("media") is None:
            return False
        lot_data["media"] = None
        return True

    candidate = {
        "thumb_url": thumb_url,
        "thumb_fallback_url": thumb_fallback_url,
        "source": source,
        "resolved_at": resolved_at or utc_now_iso(),
    }
    errs = validate_lot_media(
        candidate,
        lot_id=lot_id,
        repo_root=repo_root,
        check_local_exists=check_local_exists,
        check_local_webp=check_local_webp,
    )
    if errs:
        raise ValueError(f"Invalid media for lot `{lot_id}`: {'; '.join(errs)}")

    existing = lot_data.get("media")
    if isinstance(existing, dict) and not validate_lot_media(existing, lot_id=lot_id):
        same_payload = (
            existing.get("thumb_url") == candidate["thumb_url"]
            and existing.get("thumb_fallback_url") == candidate["thumb_fallback_url"]
            and existing.get("source") == candidate["source"]
        )
        if same_payload:
            return False

    lot_data["media"] = candidate
    return True


# ---------------------------------------------------------------------------
# Pure GMT datetime parsing & auction_state / owner gatekeepers
# ---------------------------------------------------------------------------

def parse_gmt_datetime(raw: Any) -> tuple[datetime, bool] | None:
    """Parse GMT/UTC timestamp (`YYYY-MM-DD HH:MM` or `YYYY-MM-DDTHH:MM:SSZ`) or date-only `YYYY-MM-DD`.

    Returns `(datetime_utc, has_time)` or `None` if unparseable.
    """
    if not raw:
        return None
    s = str(raw).strip()
    if not s or s.upper() in ("TBD", "N/A", "-", "—"):
        return None
    m = GMT_DATETIME_RE.fullmatch(s)
    if not m:
        # Fallback for full ISO-8601 strings with explicit timezone offsets
        try:
            iso_s = s[:-1] + "+00:00" if s.endswith("Z") else s
            dt = datetime.fromisoformat(iso_s)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(timezone.utc), ("T" in s or " " in s)
        except ValueError:
            return None
    date_part = m.group(1)
    if m.group(2) is None:
        try:
            return datetime.strptime(date_part, "%Y-%m-%d").replace(tzinfo=timezone.utc), False
        except ValueError:
            return None
    try:
        dt = datetime.strptime(date_part, "%Y-%m-%d").replace(
            hour=int(m.group(2)),
            minute=int(m.group(3)),
            second=int(m.group(4) or 0),
            tzinfo=timezone.utc,
        )
        return dt, True
    except ValueError:
        return None


def is_new_future_round(
    previous_events: list[Any],
    incoming_event: Any,
    observed_at: Any,
) -> bool:
    """Return True iff `incoming_event` is strictly in the future relative to `observed_at`
    AND strictly later than all known `previous_events` (comparing real UTC datetimes, never raw strings).
    """
    inc = parse_gmt_datetime(incoming_event)
    obs = parse_gmt_datetime(observed_at)
    if inc is None or obs is None:
        return False
    inc_dt, inc_has_time = inc
    obs_dt, _obs_has_time = obs

    # 1. Must be genuinely in the future relative to observation timestamp
    if inc_has_time:
        if inc_dt <= obs_dt:
            return False
    else:
        if inc_dt.date() <= obs_dt.date():
            return False

    # 2. Must be strictly newer than the latest previously known event timestamp
    parsed_prev = [p for p in (parse_gmt_datetime(ev) for ev in previous_events) if p is not None]
    if not parsed_prev:
        return True
    max_prev_dt, max_prev_has_time = max(parsed_prev, key=lambda x: (x[0], x[1]))
    if inc_has_time and max_prev_has_time:
        return inc_dt > max_prev_dt
    return inc_dt.date() > max_prev_dt.date()


def apply_public_auction_state(
    lot_data: dict[str, Any],
    incoming_public_state: str | None,
    *,
    observed_at: str,
    incoming_event_gmt: str | None = None,
    previous_event_gmts: list[Any] | None = None,
) -> dict[str, Any]:
    """Single core gatekeeper for autonomous public `auction_state` updates (`MONITOR`, `HISTORY`).

    Enforces:
      - only `PUBLIC_AUCTION_STATES` may be passed by autonomous actors;
      - `has_new_future_round` computed via UTC `datetime` comparison (fixing space-vs-T and date-only bugs);
      - coupled invariant: whenever resulting `auction_state != "counteroffer"`, `counteroffer_usd` is cleared to None.
    """
    inc = (incoming_public_state or "").strip().lower() or None
    if inc is not None and inc not in PUBLIC_AUCTION_STATES:
        raise ValueError(
            f"Autonomous actors may only set public auction_state ({PUBLIC_AUCTION_STATES}), got `{incoming_public_state}`"
        )

    old_state = str(lot_data.get("auction_state") or "upcoming").strip().lower()
    if previous_event_gmts is not None:
        prev_events = list(previous_event_gmts)
    else:
        lst = lot_data.get("listing") or {}
        hist_cur = ((lot_data.get("history") or {}).get("current_resolved") or {})
        prev_events = [lst.get("auction_start_gmt"), hist_cur.get("live_at_gmt")]

    has_new_future = is_new_future_round(prev_events, incoming_event_gmt, observed_at)
    merged_state = merge_auction_state(
        old_state,
        inc,
        lot_data.get("decision"),
        has_new_future_round=has_new_future,
    )
    lot_data["auction_state"] = merged_state
    cleared_co = False
    if merged_state != "counteroffer" and lot_data.get("counteroffer_usd") is not None:
        lot_data["counteroffer_usd"] = None
        cleared_co = True
    return {
        "old_auction_state": old_state,
        "new_auction_state": merged_state,
        "has_new_future_round": has_new_future,
        "cleared_counteroffer_usd": cleared_co,
    }


def apply_owner_decision(
    lot_data: dict[str, Any],
    update: dict[str, Any],
    *,
    now: str,
) -> tuple[bool, dict[str, Any] | None, str | None]:
    """Single core gatekeeper for Human Authority Boundary owner updates (`decide` & `apply-batch`).

    Mutates `lot_data` ONLY after all invariant checks pass.
    """
    lid = str(lot_data.get("lot_id") or "")
    old_dec = str(lot_data.get("decision") or "new")
    old_state = str(lot_data.get("auction_state") or "upcoming")

    dec_given = "decision" in update and update["decision"] is not None
    state_given = "auction_state" in update and update["auction_state"] is not None
    new_dec = str(update["decision"]).strip() if dec_given else old_dec
    new_state = str(update["auction_state"]).strip() if state_given else old_state
    force = bool(update.get("force", False))

    if new_dec not in DECISIONS:
        return False, None, f"invalid decision `{new_dec}`"
    if new_state not in AUCTION_STATES:
        return False, None, f"invalid auction_state `{new_state}`"

    if dec_given and not force:
        allowed = ALLOWED_DECISION_TRANSITIONS.get(old_dec, set())
        if new_dec not in allowed:
            return False, None, f"transition {old_dec} -> {new_dec} not allowed (use force to override)"

    if new_state in PARTICIPANT_AUCTION_STATES and new_dec != "bidding":
        return (
            False,
            None,
            f"participant auction_state `{new_state}` requires decision=`bidding` (got `{new_dec}`)",
        )

    if "v_limit" in update and "v_limit_usd" in update:
        return False, None, "specify only one of v_limit or v_limit_usd"
    if "counteroffer" in update and "counteroffer_usd" in update:
        return False, None, "specify only one of counteroffer or counteroffer_usd"

    v_key = "v_limit_usd" if "v_limit_usd" in update else ("v_limit" if "v_limit" in update else None)
    new_v_limit = lot_data.get("v_limit_usd")
    if v_key is not None:
        vval = update[v_key]
        if vval is None or vval == "":
            new_v_limit = None
        else:
            try:
                vf = float(vval)
            except (TypeError, ValueError):
                return False, None, f"invalid {v_key} `{vval}`"
            if vf < 0:
                return False, None, f"{v_key} must be >= 0"
            new_v_limit = int(round(vf)) if vf > 0 else None

    c_key = "counteroffer_usd" if "counteroffer_usd" in update else ("counteroffer" if "counteroffer" in update else None)
    if c_key is not None:
        cval = update[c_key]
        if cval is None or cval == "":
            new_co = None
        else:
            try:
                cf = float(cval)
            except (TypeError, ValueError):
                return False, None, f"invalid {c_key} `{cval}`"
            if cf < 0:
                return False, None, f"{c_key} must be >= 0"
            new_co = int(round(cf)) if cf > 0 else None
    elif state_given and new_state != "counteroffer":
        new_co = None
    else:
        new_co = lot_data.get("counteroffer_usd")

    if new_co is not None and (new_dec != "bidding" or new_state != "counteroffer"):
        return (
            False,
            None,
            f"counteroffer_usd requires decision=`bidding` and auction_state=`counteroffer` "
            f"(got decision=`{new_dec}`, auction_state=`{new_state}`)",
        )

    # All invariants satisfied — apply mutations
    lot_data["decision"] = new_dec
    lot_data["auction_state"] = new_state
    if dec_given or "reason" in update:
        lot_data["decision_at"] = now
    if "reason" in update:
        rval = update["reason"]
        if rval is None or str(rval).strip() == "":
            lot_data["decision_reason"] = None
        else:
            lot_data["decision_reason"] = str(rval).strip()
    if v_key is not None:
        lot_data["v_limit_usd"] = new_v_limit
    lot_data["counteroffer_usd"] = new_co

    return True, {
        "lot_id": lid,
        "vin": str(lot_data.get("vin") or "").upper(),
        "decision": f"{old_dec} -> {new_dec}",
        "auction_state": f"{old_state} -> {new_state}",
        "reason": lot_data.get("decision_reason"),
        "v_limit_usd": lot_data.get("v_limit_usd"),
        "counteroffer_usd": lot_data.get("counteroffer_usd"),
    }, None


# ---------------------------------------------------------------------------
# Vehicle Passport Gatekeeper (Provenance & Monotonic Precedence)
# ---------------------------------------------------------------------------

def parse_manufacture_year(raw_year: Any, raw_date: str | None = None) -> int | None:
    """Parse manufacture year from int/str or raw B-pillar date (`03/21`, `11/2020`).

    When both `raw_year` and `raw_date` are supplied, cross-checks that they agree.
    """
    parsed_year: int | None = None
    if raw_year not in (None, "", "null", "None", "-", "—"):
        if isinstance(raw_year, bool):
            raise ValueError(f"Invalid boolean manufacture_year: {raw_year!r}")
        yr = int(str(raw_year).strip())
        if not (2000 <= yr <= 2035):
            raise ValueError(f"manufacture_year out of range: {yr}")
        parsed_year = yr

    parsed_from_date: int | None = None
    if raw_date:
        s = str(raw_date).strip()
        if s and s.lower() not in ("null", "none", "-", "—", "unknown", "unreadable"):
            m = MFG_DATE_MM_YYYY_RE.match(s)
            if m:
                month, yr = int(m.group(1)), int(m.group(2))
                if not (1 <= month <= 12):
                    raise ValueError(f"Invalid month in manufacture_date_raw: {raw_date!r}")
                parsed_from_date = yr
            else:
                m = MFG_DATE_MM_YY_RE.match(s)
                if m:
                    month, yy = int(m.group(1)), int(m.group(2))
                    if not (1 <= month <= 12):
                        raise ValueError(f"Invalid month in manufacture_date_raw: {raw_date!r}")
                    parsed_from_date = 2000 + yy
                else:
                    m = MFG_DATE_YYYY_MM_RE.match(s)
                    if m:
                        yr, month = int(m.group(1)), int(m.group(2))
                        if not (1 <= month <= 12):
                            raise ValueError(f"Invalid month in manufacture_date_raw: {raw_date!r}")
                        parsed_from_date = yr
                    else:
                        m = MFG_DATE_YEAR_ONLY_RE.match(s)
                        if m:
                            parsed_from_date = int(m.group(1))
                        else:
                            raise ValueError(f"Cannot parse manufacture year from manufacture_date_raw={raw_date!r}")

    if parsed_year is not None and parsed_from_date is not None and parsed_year != parsed_from_date:
        raise ValueError(
            f"manufacture_year ({parsed_year}) conflicts with manufacture_date_raw ({raw_date!r} -> {parsed_from_date})"
        )
    return parsed_year if parsed_year is not None else parsed_from_date


def allowed_trims_for_line(model_rules: dict[str, Any] | None, search_cfg: dict[str, Any] | None = None) -> dict[str, str]:
    """Return case-insensitive lookup `{lower_trim: canonical_trim}` for a model line."""
    out: dict[str, str] = {}

    def _add(val: Any) -> None:
        s = str(val or "").strip()
        if s and s.lower() != "unknown":
            out.setdefault(s.lower(), s)

    if isinstance(model_rules, dict):
        vpic_cfg = model_rules.get("vpic") or {}
        for t in vpic_cfg.get("known_trims") or []:
            _add(t)
        for entry in (model_rules.get("vin_map") or {}).values():
            if not isinstance(entry, dict):
                continue
            _add(entry.get("trim"))
            for pt in entry.get("possible_trims") or []:
                _add(pt)
            for ovr in (entry.get("year_overrides") or {}).values():
                if not isinstance(ovr, dict):
                    continue
                _add(ovr.get("trim"))
                for pt in ovr.get("possible_trims") or []:
                    _add(pt)
    if isinstance(search_cfg, dict):
        tcfg = search_cfg.get("trims") or {}
        for t in tcfg.get("include") or []:
            _add(t)
        for t in tcfg.get("exclude") or []:
            _add(t)
    return out


def normalize_confirmed_trim(
    raw_trim: Any,
    model_rules: dict[str, Any] | None,
    search_cfg: dict[str, Any] | None = None,
) -> str | None:
    """Validate and normalize a trim against line aliases and allowed trims."""
    if raw_trim is None:
        return None
    s = str(raw_trim).strip()
    if not s or s.lower() in ("null", "none", "-", "—"):
        return None
    if s.lower() == "unknown":
        return "unknown"

    aliases: dict[str, str] = {}
    if isinstance(model_rules, dict):
        for src in (model_rules.get("trim_aliases") or {}, (model_rules.get("vpic") or {}).get("trim_aliases") or {}):
            if isinstance(src, dict):
                for k, v in src.items():
                    aliases[str(k).strip().lower()] = str(v).strip()

    mapped = aliases.get(s.lower(), s)
    allowed = allowed_trims_for_line(model_rules, search_cfg)
    if not allowed:
        return mapped
    canonical = allowed.get(mapped.lower())
    if canonical is None:
        valid_list = sorted(set(allowed.values()))
        line_id = (model_rules or {}).get("id") or (search_cfg or {}).get("line") or "?"
        raise ValueError(f"Unknown trim `{s}` for line `{line_id}`. Allowed trims: {valid_list}")
    return canonical


def allowed_packages_for_line(scoring_cfg: dict[str, Any] | None, line: str) -> set[str]:
    """Return canonical lowercase package keys allowed by `rules/scoring.yaml` for a line."""
    if not isinstance(scoring_cfg, dict):
        return set()
    profile = (scoring_cfg.get("profiles") or {}).get(line) or {}
    out: set[str] = set()
    for opt_cfg in (profile.get("option_bonuses") or {}).values():
        if isinstance(opt_cfg, dict):
            for pk in (opt_cfg.get("packages") or {}).keys():
                out.add(str(pk).strip().lower())
    return out


def decode_source_to_provenance(decode_source: str | None, confidence: str | None) -> str:
    """Map monitor VIN decode metadata to canonical `VEHICLE_SOURCE_RANK` source code."""
    ds = str(decode_source or "rules").strip().lower()
    conf = str(confidence or "unknown").strip().lower()
    if ds in ("vpic", "vpic_fallback") or conf == "vpic":
        return "vpic"
    if ds.startswith("vpic_"):
        return "vin_rules_low"
    if conf == "high":
        return "vin_rules_high"
    if conf == "medium":
        return "vin_rules_medium"
    return "vin_rules_low"


def create_vehicle(
    vin: str,
    line: str,
    *,
    make: str | None,
    model: str | None,
    year: int | None,
    trim: str | None,
    engine: str | None,
    body: str | None,
    drive: str | None,
    observed_at: str,
    source: str = "vin_rules_high",
    actor: str = "monitor",
    lot_id: str | None = None,
    evidence: str | None = None,
) -> dict[str, Any]:
    """Create a canonical v3 vehicle SSOT record with initial provenance."""
    vin_u = str(vin).strip().upper()
    if not VIN_RE.fullmatch(vin_u):
        raise ValueError(f"Invalid VIN: {vin!r}")
    if source not in VEHICLE_VALID_SOURCES:
        raise ValueError(f"Invalid vehicle source: {source!r}")
    if actor not in VEHICLE_ACTORS:
        raise ValueError(f"Invalid vehicle actor: {actor!r}")

    eff_trim = str(trim).strip() if trim not in (None, "") else "unknown"
    eff_body = str(body).strip() if body not in (None, "") else None
    eff_drive = str(drive).strip() if drive not in (None, "") else None
    eff_engine = str(engine).strip() if engine not in (None, "") else None

    prov: dict[str, dict[str, Any]] = {}
    if eff_trim != "unknown":
        prov["trim"] = {
            "source": source,
            "actor": actor,
            "lot_id": lot_id,
            "verified_at": observed_at,
            "evidence": evidence,
        }
    elif source == "vin_rules_low":
        prov["trim"] = {
            "source": "vin_rules_low",
            "actor": actor,
            "lot_id": lot_id,
            "verified_at": observed_at,
            "evidence": evidence,
        }
    for fld, val in (("engine", eff_engine), ("body", eff_body), ("drive", eff_drive)):
        if val not in (None, "", "unknown"):
            prov[fld] = {
                "source": source,
                "actor": actor,
                "lot_id": lot_id,
                "verified_at": observed_at,
                "evidence": evidence,
            }

    return {
        "schema_version": SCHEMA_VERSION,
        "entity": "vehicle",
        "vin": vin_u,
        "line": str(line),
        "vehicle": {
            "make": make,
            "model": model,
            "year": int(year) if year not in (None, "") else None,
            "manufacture_year": None,
            "manufacture_date_raw": None,
            "trim": eff_trim,
            "engine": eff_engine,
            "body": eff_body,
            "drive": eff_drive,
            "confirmed_packages": [],
            "window_sticker_source": None,
            "first_seen_at": observed_at,
        },
        "provenance": prov,
        "external_history_rounds": [],
    }


def apply_vehicle_facts(
    vehicle_data: dict[str, Any],
    *,
    facts: dict[str, Any],
    source: str,
    actor: str,
    observed_at: str,
    model_rules: dict[str, Any] | None = None,
    search_cfg: dict[str, Any] | None = None,
    scoring_cfg: dict[str, Any] | None = None,
    lot_id: str | None = None,
    evidence: str | None = None,
    allow_same_rank_overwrite: bool = False,
    field_sources: dict[str, str] | None = None,
    replace_packages: bool = False,
) -> dict[str, Any]:
    """Single fail-closed gatekeeper for updating `registry/vehicles/<line>/<VIN>.md` facts.

    Enforces:
      - actor -> source authorization;
      - field -> source authorization (e.g. `monitor` cannot write `manufacture_year` or `confirmed_packages`;
        `triage` cannot write `confirmed_packages`);
      - monotonic precedence (`VEHICLE_SOURCE_RANK`: weak source never overwrites strong source);
      - schema & domain validation (`normalize_confirmed_trim`, `parse_manufacture_year`,
        `year - 2 <= manufacture_year <= year`, `confirmed_packages` allowlist, required `evidence` for ranks 50–70);
      - atomic validation: raises `ValueError` or `PermissionError` before mutating `vehicle_data`.
    """
    if actor not in VEHICLE_ACTORS:
        raise ValueError(f"Unknown vehicle actor `{actor}` (allowed: {VEHICLE_ACTORS})")
    if source not in VEHICLE_VALID_SOURCES:
        raise ValueError(f"Unknown vehicle source `{source}` (allowed: {VEHICLE_VALID_SOURCES})")
    if lot_id is not None and not LOT_ID_RE.fullmatch(str(lot_id)):
        raise ValueError(f"Invalid lot_id `{lot_id}`")

    veh = vehicle_data.get("vehicle") or {}
    prov = vehicle_data.get("provenance") or {}
    line = str(vehicle_data.get("line") or "")
    model_year = veh.get("year")
    f_sources = dict(field_sources or {})

    allowed_actor_srcs = VEHICLE_ACTOR_ALLOWED_SOURCES[actor]
    if source not in allowed_actor_srcs:
        raise PermissionError(f"Actor `{actor}` is not authorized to assert source `{source}`")

    # Supported mutable passport fields
    supported_fields = set(VEHICLE_FIELD_ALLOWED_SOURCES.keys())
    unknown_keys = sorted(set(facts.keys()) - supported_fields)
    if unknown_keys:
        raise ValueError(f"Unsupported vehicle fact field(s): {', '.join(unknown_keys)}")

    def _src_for(fld: str) -> str:
        s = f_sources.get(fld, source)
        if s not in VEHICLE_VALID_SOURCES:
            raise ValueError(f"Unknown source `{s}` for field `{fld}`")
        if s not in allowed_actor_srcs:
            raise PermissionError(f"Actor `{actor}` is not authorized to assert source `{s}` for `{fld}`")
        if s not in VEHICLE_FIELD_ALLOWED_SOURCES[fld]:
            raise PermissionError(f"Source `{s}` (actor `{actor}`) is not allowed to write vehicle.{fld}")
        return s

    # Phase 1: Validate & normalize ALL incoming facts before mutating anything
    ev_clean = str(evidence).strip() if evidence is not None and str(evidence).strip() else None
    ws_source_in = facts.get("window_sticker_source")
    ws_source_clean = str(ws_source_in).strip() if ws_source_in is not None and str(ws_source_in).strip() else None

    planned: list[tuple[str, str, Any, str, str | None]] = []  # (veh_field, prov_key, norm_val, eff_src, eff_ev)
    skipped_lower: dict[str, dict[str, Any]] = {}
    warnings: list[str] = []

    def _effective_current_rank(prov_key: str, cur_val: Any) -> int:
        if cur_val in (None, "", "unknown") or (isinstance(cur_val, list) and not cur_val):
            return 0
        entry = prov.get(prov_key)
        if isinstance(entry, dict) and entry.get("source") in VEHICLE_SOURCE_RANK:
            return VEHICLE_SOURCE_RANK[entry["source"]]
        return 0

    def _check_evidence(eff_src: str, eff_ev: str | None, fld: str) -> None:
        if eff_src in VEHICLE_EVIDENCE_REQUIRED_SOURCES and not eff_ev:
            raise ValueError(f"Non-empty `evidence` is required for source `{eff_src}` on field `{fld}`")

    # 1a. trim
    if "trim" in facts and facts["trim"] is not None:
        s_trim = _src_for("trim")
        norm_trim = normalize_confirmed_trim(facts["trim"], model_rules, search_cfg)
        if norm_trim is not None:
            if norm_trim == "unknown" and s_trim in ("triage_visual", "door_sticker", "window_sticker"):
                raise ValueError(f"Cannot confirm `trim: unknown` via verification source `{s_trim}`")
            eff_ev = ev_clean or (ws_source_clean if s_trim == "window_sticker" else None)
            _check_evidence(s_trim, eff_ev, "trim")
            planned.append(("trim", "trim", norm_trim, s_trim, eff_ev))

    # 1b. engine / body / drive
    for fld in ("engine", "body", "drive"):
        if fld in facts and facts[fld] is not None:
            s_fld = _src_for(fld)
            val_s = str(facts[fld]).strip()
            if not val_s or val_s.lower() in ("null", "none", "-", "—"):
                continue
            if val_s.lower() == "unknown" and s_fld in ("triage_visual", "door_sticker", "window_sticker"):
                raise ValueError(f"Cannot confirm `{fld}: unknown` via verification source `{s_fld}`")
            eff_ev = ev_clean or (ws_source_clean if s_fld == "window_sticker" else None)
            _check_evidence(s_fld, eff_ev, fld)
            planned.append((fld, fld, val_s, s_fld, eff_ev))

    # 1c. manufacture_year + manufacture_date_raw (coupled under provenance key `manufacture_year`)
    has_mfg_yr = "manufacture_year" in facts and facts["manufacture_year"] not in (None, "", "null", "None", "-", "—")
    has_mfg_raw = "manufacture_date_raw" in facts and facts["manufacture_date_raw"] not in (None, "", "null", "None", "-", "—")
    if has_mfg_yr or has_mfg_raw:
        s_mfg = _src_for("manufacture_year")
        if has_mfg_raw:
            _src_for("manufacture_date_raw")
        raw_date_s = str(facts.get("manufacture_date_raw") or "").strip() or None
        if raw_date_s and raw_date_s.lower() in ("null", "none", "-", "—", "unknown", "unreadable"):
            raw_date_s = None
        norm_mfg_yr = parse_manufacture_year(facts.get("manufacture_year"), raw_date_s)
        if norm_mfg_yr is not None:
            if model_year is not None:
                my_i = int(model_year)
                if not (my_i - 2 <= norm_mfg_yr <= my_i):
                    raise ValueError(
                        f"manufacture_year ({norm_mfg_yr}) is outside plausible range [{my_i - 2}, {my_i}] for MY{my_i}"
                    )
            eff_ev = ev_clean or (ws_source_clean if s_mfg == "window_sticker" else None) or (
                f"B-pillar certification label {raw_date_s}" if (s_mfg == "door_sticker" and raw_date_s) else None
            )
            _check_evidence(s_mfg, eff_ev, "manufacture_year")
            planned.append(("manufacture_year", "manufacture_year", norm_mfg_yr, s_mfg, eff_ev))
            if raw_date_s is not None:
                planned.append(("manufacture_date_raw", "manufacture_year", raw_date_s, s_mfg, eff_ev))

    # 1d. confirmed_packages + window_sticker_source (coupled under provenance key `confirmed_packages`)
    has_pkgs = "confirmed_packages" in facts and facts["confirmed_packages"] is not None
    has_ws_src = "window_sticker_source" in facts and ws_source_clean is not None
    if has_pkgs or has_ws_src:
        s_pkg = _src_for("confirmed_packages" if has_pkgs else "window_sticker_source")
        if has_ws_src:
            _src_for("window_sticker_source")
        eff_ev = ev_clean or ws_source_clean or veh.get("window_sticker_source")
        _check_evidence(s_pkg, eff_ev, "confirmed_packages")
        if has_pkgs:
            raw_pkgs = facts["confirmed_packages"]
            if not isinstance(raw_pkgs, (list, tuple, set)):
                raise ValueError("confirmed_packages must be a list of strings")
            norm_pkgs = sorted({str(p).strip().lower() for p in raw_pkgs if str(p).strip()})
            if norm_pkgs and scoring_cfg:
                allowed_pkgs = allowed_packages_for_line(scoring_cfg, line)
                bad_pkgs = sorted(set(norm_pkgs) - allowed_pkgs)
                if bad_pkgs:
                    raise ValueError(
                        f"Unknown confirmed_packages {bad_pkgs} for line `{line}` (allowed: {sorted(allowed_pkgs)})"
                    )
            if replace_packages and s_pkg == "owner":
                merged_pkgs = norm_pkgs
            else:
                merged_pkgs = sorted(set(veh.get("confirmed_packages") or []) | set(norm_pkgs))
            planned.append(("confirmed_packages", "confirmed_packages", merged_pkgs, s_pkg, eff_ev))
        if has_ws_src:
            planned.append(("window_sticker_source", "confirmed_packages", ws_source_clean, s_pkg, eff_ev))

    # Phase 2: Precedence & conflict resolution (still before mutating!)
    mutations: list[tuple[str, str, Any, Any, str, str | None]] = []  # (veh_field, prov_key, old_val, new_val, eff_src, eff_ev)
    for veh_field, prov_key, new_val, eff_src, eff_ev in planned:
        cur_val = veh.get(veh_field)
        inc_rank = VEHICLE_SOURCE_RANK[eff_src]
        cur_prov_val = veh.get(prov_key)
        cur_rank = _effective_current_rank(prov_key, cur_prov_val)

        # Allow filling manufacture_date_raw / window_sticker_source when paired field already at same rank
        if veh_field in ("manufacture_date_raw", "window_sticker_source") and cur_val is None and inc_rank >= cur_rank:
            mutations.append((veh_field, prov_key, cur_val, new_val, eff_src, eff_ev))
            continue

        if inc_rank < cur_rank:
            skipped_lower[veh_field] = {
                "incoming": new_val,
                "incoming_source": eff_src,
                "kept": cur_val,
                "kept_source": (prov.get(prov_key) or {}).get("source"),
            }
            continue

        if cur_val == new_val:
            # Idempotent no-op when value and rank are unchanged (or lower); if strictly higher rank, upgrade provenance!
            if inc_rank > cur_rank:
                mutations.append((veh_field, prov_key, cur_val, new_val, eff_src, eff_ev))
            continue

        if inc_rank > cur_rank:
            mutations.append((veh_field, prov_key, cur_val, new_val, eff_src, eff_ev))
            continue

        # inc_rank == cur_rank and cur_val != new_val
        if eff_src == "owner":
            mutations.append((veh_field, prov_key, cur_val, new_val, eff_src, eff_ev))
        elif eff_src in VEHICLE_EVIDENCE_REQUIRED_SOURCES:
            # Union extension of confirmed_packages from window_sticker is monotonic
            if veh_field == "confirmed_packages" and set(cur_val or []).issubset(set(new_val or [])):
                mutations.append((veh_field, prov_key, cur_val, new_val, eff_src, eff_ev))
            elif allow_same_rank_overwrite:
                mutations.append((veh_field, prov_key, cur_val, new_val, eff_src, eff_ev))
            else:
                raise ValueError(
                    f"Conflict on vehicle.{veh_field} for VIN {vehicle_data.get('vin')}: "
                    f"existing `{cur_val}` ({(prov.get(prov_key) or {}).get('source')}) vs incoming `{new_val}` ({eff_src}). "
                    "Pass force/allow_same_rank_overwrite=True to override at equal rank."
                )
        else:
            # Automated rank (10..40) with existing non-empty value at same rank: preserve existing & warn
            if cur_val in (None, "", "unknown"):
                mutations.append((veh_field, prov_key, cur_val, new_val, eff_src, eff_ev))
            else:
                warnings.append(
                    f"vehicle.{veh_field}: kept existing `{cur_val}` over equal-rank automated `{new_val}` ({eff_src})"
                )

    # Phase 3: Commit validated mutations
    veh_mut = vehicle_data.setdefault("vehicle", {})
    prov_mut = vehicle_data.setdefault("provenance", {})
    applied: dict[str, Any] = {}
    changed = False

    for veh_field, prov_key, old_val, new_val, eff_src, eff_ev in mutations:
        if veh_mut.get(veh_field) != new_val:
            veh_mut[veh_field] = new_val
            changed = True
            applied[veh_field] = {"from": old_val, "to": new_val, "source": eff_src}
        new_prov_entry = {
            "source": eff_src,
            "actor": actor,
            "lot_id": lot_id,
            "verified_at": observed_at,
            "evidence": eff_ev,
        }
        cur_p = prov_mut.get(prov_key)
        # Preserve existing provenance verified_at if only value didn't change and source didn't upgrade
        if cur_p is None or VEHICLE_SOURCE_RANK.get(str(cur_p.get("source") or ""), 0) < VEHICLE_SOURCE_RANK[eff_src] or old_val != new_val:
            if cur_p != new_prov_entry:
                prov_mut[prov_key] = new_prov_entry
                changed = True

    return {
        "changed": changed,
        "applied": applied,
        "skipped_lower_precedence": skipped_lower,
        "warnings": warnings,
    }


# ---------------------------------------------------------------------------
# Pure Derived Projections: DESIRE (D) & Aggregated Open Questions / Warnings
# ---------------------------------------------------------------------------

def compute_s_mileage(mileage_k: float | None, v_max: float = 75.0, p: float = 3.0) -> float | None:
    """Cubic (power) mileage score on [0, v_max]. Never extrapolates outside range."""
    if mileage_k is None or v_max <= 0 or p <= 1.0:
        return None
    v = float(mileage_k)
    if v < 0.0 or v > float(v_max):
        return None
    return 100.0 * (1.0 - ((v / float(v_max)) ** float(p)))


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

    scores["mileage"] = compute_s_mileage(mileage_k, v_max=v_max, p=p)

    s_engine: float | None = None
    if engine:
        eng_map = profile.get("engine_scores") or {}
        if engine in eng_map:
            s_engine = float(eng_map[engine])
    scores["engine"] = s_engine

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


def compute_lot_desire(
    vehicle_data: dict[str, Any] | None,
    lot_data: dict[str, Any],
    scoring_cfg: dict[str, Any] | None,
) -> dict[str, Any] | None:
    """Pure derived projection of DESIRE (D) from SSOT vehicle + lot.listing.mileage_k + rules/scoring.yaml.

    Returns `None` when:
      - the line has no profile in `rules/scoring.yaml`, OR
      - `vehicle.trim` is confirmed (not unknown) and excluded / absent from `profile.trim_by_year`.
    """
    if not isinstance(scoring_cfg, dict) or not vehicle_data:
        return None
    line = str(lot_data.get("line") or vehicle_data.get("line") or "")
    profile = (scoring_cfg.get("profiles") or {}).get(line)
    if not isinstance(profile, dict):
        return None

    veh = vehicle_data.get("vehicle") or {}
    lst = lot_data.get("listing") or {}

    raw_trim = veh.get("trim")
    scored_trims = profile.get("trim_by_year") or {}
    if raw_trim is not None and str(raw_trim).strip() and str(raw_trim).strip().lower() != "unknown":
        canon_trim = str(raw_trim).strip()
        if canon_trim not in scored_trims:
            return None
        eff_trim: str | None = canon_trim
    else:
        eff_trim = None

    eff_engine = veh.get("engine")
    if not eff_engine:
        eng_scores = profile.get("engine_scores") or {}
        if len(eng_scores) == 1:
            eff_engine = next(iter(eng_scores.keys()))

    return compute_desirability(
        profile=profile,
        year=veh.get("year"),
        trim=eff_trim,
        engine=eff_engine,
        mileage_k=lst.get("mileage_k"),
        confirmed_packages=veh.get("confirmed_packages") or [],
    )


def customs_cliff_params(scoring_cfg: dict[str, Any] | None) -> tuple[int, int]:
    """Return `(default_declaration_year, excise_age_cliff)` from `rules/scoring.yaml`."""
    va_cfg = (scoring_cfg or {}).get("value_assessment") or {}
    decl_yr = int(va_cfg.get("default_declaration_year", 2027))
    cliff = int((va_cfg.get("customs_georgia") or {}).get("excise_age_cliff", 6))
    return decl_yr, cliff


_customs_cliff_params = customs_cliff_params


def _estimate_excise_cliff_penalty_usd(scoring_cfg: dict[str, Any] | None, line: str | None) -> int:
    cfg = scoring_cfg or {}
    prof = (cfg.get("profiles") or {}).get(str(line or "")) or {}
    va_cfg = cfg.get("value_assessment") or {}
    cust = va_cfg.get("customs_georgia") or {}
    cc = int(prof.get("engine_cc", 1984))
    r_le = float(cust.get("excise_rate_le_6_gel", 1.50))
    r_gt = float(cust.get("excise_rate_gt_6_gel", 4.50))
    gel_per_usd = float(va_cfg.get("gel_per_usd", 2.59)) or 2.59
    extra_usd = (cc * max(0.0, r_gt - r_le)) / gel_per_usd
    return int(round(extra_usd / 100.0) * 100)


def collect_lot_warnings(
    lot_data: dict[str, Any],
    vehicle_data: dict[str, Any] | None,
    scoring_cfg: dict[str, Any] | None = None,
) -> dict[str, list[str]]:
    """Aggregate domain-owned open questions and pure derived passport/staleness warnings."""
    decl_yr, cliff = _customs_cliff_params(scoring_cfg)
    veh = (vehicle_data or {}).get("vehicle") or {}
    line = (vehicle_data or {}).get("line") or lot_data.get("line")
    lst = lot_data.get("listing") or {}
    hist = lot_data.get("history") if isinstance(lot_data.get("history"), dict) else None
    rep = lot_data.get("repair") if isinstance(lot_data.get("repair"), dict) else None
    val = lot_data.get("value") if isinstance(lot_data.get("value"), dict) else None

    passport_w: list[str] = []
    if veh:
        raw_trim = veh.get("trim")
        if raw_trim is None or str(raw_trim).strip().lower() in ("", "unknown"):
            passport_w.append(
                "Неизвестный/низкоуверенный код VIN (`trim: unknown`): требуется паспортный триаж (`TRIAGE.md`)."
            )
        mfg_yr = veh.get("manufacture_year")
        if mfg_yr is not None and (decl_yr - int(mfg_yr)) > cliff:
            raw_tag = f" (шильдик `{veh['manufacture_date_raw']}`)" if veh.get("manufacture_date_raw") else ""
            pen_usd = _estimate_excise_cliff_penalty_usd(scoring_cfg, line)
            pen_str = f"{pen_usd:,}".replace(",", " ")
            passport_w.append(
                f"Фактический год выпуска {int(mfg_yr)}{raw_tag}: при декларировании в {decl_yr} г. возраст > {cliff} лет, тройной акциз Грузии (+~${pen_str})."
            )

    listing_w = [str(q) for q in (lst.get("open_questions") or []) if str(q).strip()]

    history_w: list[str] = []
    if hist is not None:
        for c in (hist.get("unresolved_conflicts") or []):
            cs = str(c).strip()
            if cs and cs not in history_w:
                history_w.append(cs)
        cur_r = hist.get("current_resolved") or {}
        sale_type = cur_r.get("sale_type") or hist.get("sale_type")
        reserve = cur_r.get("seller_reserve_usd") if cur_r.get("seller_reserve_usd") is not None else hist.get("seller_reserve_usd")
        if (
            sale_type == "On Minimum Bid"
            and reserve is None
            and not hist.get("sold_confirmed")
            and str(lot_data.get("auction_state") or "") not in FINAL_AUCTION_STATES
        ):
            msg = "Тип продажи `On Minimum Bid`, но числовой `Seller Reserve` не раскрыт."
            if msg not in history_w:
                history_w.append(msg)

    repair_w: list[str] = []
    if rep is not None:
        for bi in (rep.get("blocking_issues") or []):
            bis = str(bi).strip()
            if bis and bis not in repair_w:
                repair_w.append(bis)

    staleness_w: list[str] = []
    mfg_yr = veh.get("manufacture_year") if veh else None
    if mfg_yr is not None:
        if val is not None:
            v_mfg = (val.get("customs") or {}).get("manufacture_year")
            if v_mfg is not None and int(v_mfg) != int(mfg_yr):
                staleness_w.append(
                    f"[VALUE] Расчёт V устарел: выполнен для года выпуска `{int(v_mfg)}`, но в паспорте подтверждён `{int(mfg_yr)}` — пересчитать `VALUE.md`."
                )
        if rep is not None:
            gates = rep.get("gates") or []
            if any(isinstance(g, dict) and g.get("code") == "my2021_manufacture_year_unverified" for g in gates):
                staleness_w.append(
                    f"[REPAIR] Гейт MY2021 в R устарел: год выпуска `{int(mfg_yr)}` уже подтверждён в паспорте."
                )

    return {
        "passport": passport_w,
        "listing": listing_w,
        "history": history_w,
        "repair": repair_w,
        "staleness": staleness_w,
    }


def flatten_open_questions(
    warnings_by_domain: dict[str, list[str]],
    *,
    include_history_and_repair: bool = True,
) -> list[str]:
    """Flatten domain warnings into an ordered deduplicated list for card Markdown or data.json."""
    out: list[str] = []

    def _push(msg: str) -> None:
        if msg and msg not in out:
            out.append(msg)

    for q in warnings_by_domain.get("passport") or []:
        _push(q)
    for q in warnings_by_domain.get("listing") or []:
        _push(q)
    for q in warnings_by_domain.get("staleness") or []:
        _push(q)
    if include_history_and_repair:
        for q in warnings_by_domain.get("history") or []:
            _push(q if q.startswith("[HISTORY]") else f"[HISTORY] {q}")
        for q in warnings_by_domain.get("repair") or []:
            _push(q if q.startswith("[REPAIR]") else f"[REPAIR] {q}")
    return out


# ---------------------------------------------------------------------------
# Search (Hypothesis) loading & dynamic matching
# ---------------------------------------------------------------------------

def load_searches(repo_root: Path) -> dict[str, dict[str, Any]]:
    searches_dir = repo_root / "searches"
    out: dict[str, dict[str, Any]] = {}
    if not searches_dir.exists():
        return out
    for sp in sorted(searches_dir.glob("*.yaml")):
        cfg = load_yaml_file(sp)
        if not isinstance(cfg, dict) or not cfg.get("id"):
            continue
        sid = str(cfg["id"])
        cfg = dict(cfg)
        cfg.setdefault("line", sid)
        cfg.setdefault("status", "active")
        cfg["_path"] = sp.relative_to(repo_root).as_posix()
        out[sid] = cfg
    return out


def searches_by_line(searches: dict[str, dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for scfg in searches.values():
        grouped[str(scfg.get("line") or scfg["id"])].append(scfg)
    return dict(grouped)


def evaluate_lot_against_search(
    vehicle_data: dict[str, Any],
    lot_data: dict[str, Any],
    search_cfg: dict[str, Any],
    common_rules: dict[str, Any] | None = None,
) -> tuple[bool, list[str]]:
    """Dynamically check whether a (vehicle, lot) pair matches current search criteria."""
    veh = vehicle_data.get("vehicle") or {}
    lst = lot_data.get("listing") or {}

    if str(vehicle_data.get("line") or "") != str(search_cfg.get("line") or search_cfg.get("id") or ""):
        return False, [f"line_mismatch:{vehicle_data.get('line')}"]

    reasons = domain_rules.evaluate_vehicle_criteria(
        veh,
        search_cfg,
        year=veh.get("year"),
        mileage_k=lst.get("mileage_k"),
    )

    # Damage exclusions
    reasons.extend(
        domain_rules.find_damage_exclusions(
            None,
            lst.get("damage"),
            lst.get("secondary_damage"),
            common_rules or {},
            search_cfg,
        )
    )

    # Seller check
    if str(search_cfg.get("seller") or "") == "insurance_only":
        if str(lst.get("seller_status") or "").lower() == "non_insurer":
            reasons.append("seller_non_insurer")

    return (len(reasons) == 0), reasons


def merge_auction_state(
    current_state: str | None,
    incoming_public_state: str | None,
    decision: str | None,
    *,
    has_new_future_round: bool = False,
) -> str:
    """Update auction_state from public signals without overwriting participant or terminal states."""
    cur = (current_state or "upcoming").strip().lower()
    inc = (incoming_public_state or "").strip().lower()
    dec = (decision or "new").strip().lower()

    if not inc:
        return cur
    if cur == "won":
        # Terminal victory confirmed by owner: public "sold" must NEVER downgrade it
        return "won"
    if cur == "sold":
        # Terminal confirmed sale: lagging public listings must NEVER downgrade it
        return "sold"
    if cur == "delisted":
        # Confirmed delisting: lagging signals must NOT roll it back;
        # only a genuinely new future round on the same lot_id reopens upcoming/live.
        if has_new_future_round and inc in ("upcoming", "live"):
            return inc
        return "delisted"
    if cur in ("counteroffer", "refused") and dec == "bidding":
        # Only transition back to upcoming/live if a genuinely new future round has opened
        if has_new_future_round and inc in ("upcoming", "live"):
            return inc
        return cur
    return inc


# ---------------------------------------------------------------------------
# Card parsing & loading
# ---------------------------------------------------------------------------

def parse_card_text(text: str) -> tuple[dict[str, Any], str]:
    m = FRONTMATTER_RE.match(text)
    if not m:
        raise ValueError("Missing YAML frontmatter block")
    data = load_yaml_text(m.group(1))
    if not isinstance(data, dict):
        raise ValueError("Card frontmatter root must be a YAML mapping")
    body = text[m.end():]
    return data, body


def _extract_manual_notes(body: str) -> str | None:
    m = NOTES_SECTION_RE.search(body or "")
    if not m:
        return None
    notes = m.group(1).strip()
    return notes if notes else None


def load_all_vehicles(repo_root: Path) -> dict[str, dict[str, Any]]:
    """Load all SSOT vehicle cards keyed by uppercase 17-char VIN.

    Public contract keys attached to every returned vehicle dict (in addition to YAML frontmatter):
      - `_path` (`str`): repo-relative POSIX path to the Markdown card (`registry/vehicles/<line>/<VIN>.md`).
      - `_notes` (`str | None`): preserved manual `## Заметки` section text, or `None` if absent.
    """
    root = repo_root / "registry" / "vehicles"
    out: dict[str, dict[str, Any]] = {}
    if not root.exists():
        return out
    for md in sorted(root.rglob("*.md")):
        data, body = parse_card_text(md.read_text(encoding="utf-8"))
        vin = str(data.get("vin") or md.stem).upper()
        data["vin"] = vin
        data["_path"] = md.relative_to(repo_root).as_posix()
        data["_notes"] = _extract_manual_notes(body)
        out[vin] = data
    return out


def load_all_lots(repo_root: Path) -> dict[str, dict[str, Any]]:
    """Load all SSOT lot cards keyed by `lot_id` (`0-*` / `1-*`).

    Public contract keys attached to every returned lot dict (in addition to YAML frontmatter):
      - `_path` (`str`): repo-relative POSIX path to the Markdown card (`registry/lots/<line>/<lot_id>.md`).
      - `_notes` (`str | None`): preserved manual `## Заметки` section text, or `None` if absent.
    """
    root = repo_root / "registry" / "lots"
    out: dict[str, dict[str, Any]] = {}
    if not root.exists():
        return out
    for md in sorted(root.rglob("*.md")):
        data, body = parse_card_text(md.read_text(encoding="utf-8"))
        lid = str(data.get("lot_id") or md.stem)
        data["lot_id"] = lid
        if data.get("vin"):
            data["vin"] = str(data["vin"]).upper()
        data["_path"] = md.relative_to(repo_root).as_posix()
        data["_notes"] = _extract_manual_notes(body)
        out[lid] = data
    return out


def strip_internal_keys(data: dict[str, Any]) -> dict[str, Any]:
    """Return a shallow copy of a loaded card dict without `_`-prefixed metadata keys (`_path`, `_notes`)."""
    return {k: v for k, v in data.items() if not str(k).startswith("_")}


_strip_internal_keys = strip_internal_keys


# ---------------------------------------------------------------------------
# Canonical card rendering (YAML SSOT frontmatter + clean Markdown view)
# ---------------------------------------------------------------------------

def trim_display(veh: dict[str, Any]) -> str:
    """Format canonical trim + engine display string from a vehicle `vehicle` dict."""
    trim = veh.get("trim") or "unknown"
    eng = veh.get("engine")
    if trim == "unknown":
        return f"unknown ({eng})" if eng else "unknown"
    if eng:
        eng_tokens = re.findall(r"[a-z0-9.]+", str(eng).lower())
        trim_tokens = set(re.findall(r"[a-z0-9.]+", str(trim).lower()))
        if not (eng_tokens and all(tok in trim_tokens for tok in eng_tokens)):
            return f"{trim} {eng}"
    return str(trim)


_trim_display = trim_display


def _same_auction_date(a: Any, b: Any) -> bool:
    """Return True iff two auction event timestamps refer to the same round (UTC datetime/date)."""
    pa = parse_gmt_datetime(a)
    pb = parse_gmt_datetime(b)
    if pa is None and pb is None:
        return True
    if pa is None or pb is None:
        return False
    dt_a, has_t_a = pa
    dt_b, has_t_b = pb
    if has_t_a and has_t_b:
        return dt_a == dt_b
    return dt_a.date() == dt_b.date()


def lot_effective_prices(lot: dict[str, Any]) -> dict[str, Any]:
    """Merge effective bid/reserve/Buy Now/dates choosing the fresher source (`listing` vs `history`).

    Rules:
      - If lot is not in `FINAL_AUCTION_STATES` and `last_seen_at > history.last_checked_at`,
        `listing` is primary for `live_at_gmt`, `current_bid_usd`, and `buy_now_usd`.
        Empty `current_bid_usd` / `buy_now_usd` falls back to `history` only on the same round date;
        `timed_at_gmt` from `history` is cleared when `listing` carries a different round date.
      - Otherwise (`history` is newer/equal, timestamps missing, or lot is final), `history` wins.
      - `seller_reserve_usd` and `sale_type` always come from `history`.
    """
    lst = lot.get("listing") or {}
    hist = lot.get("history") or {}
    cur_h = hist.get("current_resolved") or {}

    res = cur_h.get("seller_reserve_usd") if cur_h.get("seller_reserve_usd") is not None else hist.get("seller_reserve_usd")
    sale_type = cur_h.get("sale_type") or hist.get("sale_type")

    astate = str(lot.get("auction_state") or "upcoming").strip().lower()
    lst_seen_p = parse_gmt_datetime(lot.get("last_seen_at"))
    hist_chk_p = parse_gmt_datetime(hist.get("last_checked_at"))
    listing_is_newer = bool(
        astate not in FINAL_AUCTION_STATES
        and lst_seen_p is not None
        and hist_chk_p is not None
        and lst_seen_p[0] > hist_chk_p[0]
    )

    lst_live = lst.get("auction_start_gmt")
    hist_live = cur_h.get("live_at_gmt")

    if listing_is_newer:
        if lst_live:
            same_round = _same_auction_date(lst_live, hist_live)
            live = lst_live
            timed = cur_h.get("timed_at_gmt") if same_round else None
        else:
            hist_live_p = parse_gmt_datetime(hist_live)
            hist_is_past = bool(
                hist_live_p is not None
                and (
                    hist_live_p[0] < lst_seen_p[0]
                    if hist_live_p[1]
                    else hist_live_p[0].date() < lst_seen_p[0].date()
                )
            )
            if hist_live and not hist_is_past:
                same_round = True
                live = hist_live
                timed = cur_h.get("timed_at_gmt")
            else:
                same_round = hist_live is None
                live = None
                timed = cur_h.get("timed_at_gmt") if same_round else None

        lst_cb = lst.get("current_bid_usd")
        lst_bn = lst.get("buy_now_usd")
        cb = lst_cb if lst_cb is not None else (cur_h.get("current_bid_usd") if same_round else None)
        bn = lst_bn if lst_bn is not None else (cur_h.get("buy_now_usd") if same_round else None)
    else:
        cb = cur_h.get("current_bid_usd") if cur_h.get("current_bid_usd") is not None else lst.get("current_bid_usd")
        bn = cur_h.get("buy_now_usd") if cur_h.get("buy_now_usd") is not None else lst.get("buy_now_usd")
        live = hist_live or lst_live
        timed = cur_h.get("timed_at_gmt")

    return {
        "current_bid_usd": cb,
        "seller_reserve_usd": res,
        "buy_now_usd": bn,
        "live_at_gmt": live,
        "timed_at_gmt": timed,
        "sale_type": sale_type,
    }


_lot_effective_prices = lot_effective_prices


def _fmt_price_compact(prices: dict[str, Any]) -> str:
    parts: list[str] = []
    if prices.get("current_bid_usd") is not None:
        parts.append(f"Bid {fmt_usd(prices['current_bid_usd'])}")
    if prices.get("seller_reserve_usd") is not None:
        parts.append(f"Res {fmt_usd(prices['seller_reserve_usd'])}")
    if prices.get("buy_now_usd") is not None:
        parts.append(f"BN {fmt_usd(prices['buy_now_usd'])}")
    return " / ".join(parts) if parts else "—"


def _fmt_d_cell(desire: dict[str, Any] | None) -> str:
    if not desire:
        return "—"
    if desire.get("provisional"):
        return f"~{desire.get('d_min')}–{desire.get('d_max')}"
    val = desire.get("d_display")
    return f"**{val:.1f}**" if isinstance(val, (int, float)) else "—"


def _fmt_r_cell(repair: dict[str, Any] | None) -> str:
    if not repair:
        return "—"
    if repair.get("r_display") is not None:
        return f"`R={repair['r_display']}`"
    if repair.get("evaluated"):
        return f"`R~{repair.get('r_min')}–{repair.get('r_max')}`"
    gates = [g["code"] for g in (repair.get("gates") or []) if g.get("severity") in ("blocking_check", "warning")]
    return f"`{','.join(gates[:2])}`" if gates else "—"


def _fmt_v_cell(value: dict[str, Any] | None) -> str:
    if not value:
        return "—"
    sc = value.get("scenarios") or {}
    bm = value.get("b_max") or {}
    if sc.get("expected") and sc["expected"].get("total_cost_at_ref_bid_usd") is not None:
        c_exp = fmt_usd(sc["expected"]["total_cost_at_ref_bid_usd"])
        disc = sc["expected"].get("discount_pct")
        b15 = (bm.get("expected") or {}).get("discount_15pct")
        parts = [f"all-in {c_exp}"]
        if disc is not None:
            parts[0] += f" ({disc:+.1f}%)"
        if b15 is not None:
            parts.append(f"b15 {fmt_usd(b15)}")
        return " / ".join(parts)
    landed = value.get("landed_before_repair_usd")
    if landed is not None:
        return f"до рем. {fmt_usd(landed)}"
    return "—"


def normalize_provenance_for_yaml(raw_prov: Any) -> dict[str, dict[str, Any]]:
    """Normalize a vehicle `provenance` mapping into canonical key order."""
    if not isinstance(raw_prov, dict):
        return {}
    out: dict[str, dict[str, Any]] = {}
    for fld in VEHICLE_TRACKED_PROVENANCE_FIELDS:
        entry = raw_prov.get(fld)
        if not isinstance(entry, dict):
            continue
        out[fld] = {
            "source": entry.get("source"),
            "actor": entry.get("actor"),
            "lot_id": entry.get("lot_id"),
            "verified_at": entry.get("verified_at"),
            "evidence": entry.get("evidence"),
        }
    # Preserve any unexpected keys so audit can report them rather than silently dropping
    for k, entry in raw_prov.items():
        if k not in out and isinstance(entry, dict):
            out[str(k)] = dict(entry)
    return out


_normalize_provenance_for_yaml = normalize_provenance_for_yaml


def render_vehicle_card(
    vehicle_data: dict[str, Any],
    related_lots: list[dict[str, Any]],
    *,
    notes: str | None = None,
    scoring_cfg: dict[str, Any] | None = None,
) -> str:
    clean = _strip_internal_keys(vehicle_data)
    clean["schema_version"] = SCHEMA_VERSION
    clean["entity"] = "vehicle"
    clean["vin"] = str(clean["vin"]).upper()
    clean.setdefault("external_history_rounds", [])

    veh = clean.get("vehicle") or {}
    prov = _normalize_provenance_for_yaml(clean.get("provenance"))
    vin = clean["vin"]
    line = str(clean["line"])
    td = _trim_display(veh)
    mfg = veh.get("manufacture_year")
    mfg_raw = veh.get("manufacture_date_raw")
    mfg_str = f"{mfg}" + (f" (`{mfg_raw}`)" if mfg_raw else "") if mfg else "Не подтверждён"
    pkgs = veh.get("confirmed_packages") or []
    pkg_str = ", ".join(f"`{p}`" for p in pkgs) if pkgs else "—"
    if veh.get("window_sticker_source"):
        pkg_str += f" ({veh['window_sticker_source']})"

    # Order YAML keys deterministically
    ordered_fm = {
        "schema_version": SCHEMA_VERSION,
        "entity": "vehicle",
        "vin": vin,
        "line": line,
        "vehicle": {
            "make": veh.get("make"),
            "model": veh.get("model"),
            "year": veh.get("year"),
            "manufacture_year": veh.get("manufacture_year"),
            "manufacture_date_raw": veh.get("manufacture_date_raw"),
            "trim": veh.get("trim"),
            "engine": veh.get("engine"),
            "body": veh.get("body"),
            "drive": veh.get("drive"),
            "confirmed_packages": list(pkgs),
            "window_sticker_source": veh.get("window_sticker_source"),
            "first_seen_at": veh.get("first_seen_at"),
        },
        "provenance": prov,
        "external_history_rounds": clean.get("external_history_rounds") or [],
    }

    lines = [
        "---",
        dump_yaml(ordered_fm).rstrip("\n"),
        "---",
        "",
        f"# {veh.get('year') or '?'} {veh.get('make') or ''} {veh.get('model') or ''} {td} — {vin}".replace("  ", " "),
        "",
        "## Паспорт",
        "",
        "| Параметр | Значение |",
        "|---|---|",
        f"| VIN | `{vin}` |",
        f"| Линейка | `{line}` |",
        f"| Модель / MY | {veh.get('year') or '?'} {veh.get('make') or ''} {veh.get('model') or ''} |",
        f"| Год выпуска (шильдик) | {mfg_str} |",
        f"| Комплектация / мотор | {td} |",
        f"| Кузов / привод | {veh.get('body') or '—'} / {veh.get('drive') or '—'} |",
        f"| Подтверждённые пакеты | {pkg_str} |",
        f"| Впервые замечен | `{veh.get('first_seen_at') or '—'}` |",
    ]

    ev_rows: list[str] = []
    for pfld in ("trim", "manufacture_year", "confirmed_packages"):
        pe = prov.get(pfld)
        if isinstance(pe, dict) and pe.get("evidence"):
            ev_rows.append(f"`{pfld}` (`{pe.get('source')}`): {pe['evidence']}")
    if ev_rows:
        lines.append(f"| Подтверждения (`provenance`) | {'; '.join(ev_rows)} |")

    lines.extend([
        "",
        "## Лоты",
        "",
        "<!-- auto:vehicle-lots:start -->",
    ])

    sorted_lots = sorted(
        related_lots,
        key=lambda x: (str(x.get("first_seen_at") or ""), str(x.get("lot_id") or "")),
        reverse=True,
    )
    if sorted_lots:
        lines.extend([
            "| Лот | Площадка | Состояние торгов | Решение | Пробег | `D` | `R` | Ставка / Резерв / BN | Торги (GMT) |",
            "|---|---|---|---|---:|---:|---|---|---|",
        ])
        for lot in sorted_lots:
            lid = lot["lot_id"]
            lline = lot.get("line") or line
            rel_link = f"[{lid}](../../lots/{lline}/{lid}.md)"
            lst = lot.get("listing") or {}
            prices = _lot_effective_prices(lot)
            dec = str(lot.get("decision") or "new")
            if lot.get("decision_reason"):
                dec += f" ({lot['decision_reason']})"
            astate = str(lot.get("auction_state") or "upcoming")
            if astate == "counteroffer" and lot.get("counteroffer_usd") is not None:
                astate += f" ({fmt_usd(lot['counteroffer_usd'])})"
            mk = f"{lst['mileage_k']}k" if lst.get("mileage_k") is not None else "—"
            live_s = str(prices.get("live_at_gmt") or "TBD")
            d_proj = compute_lot_desire(ordered_fm, lot, scoring_cfg)
            lines.append(
                f"| {rel_link} | {lot.get('platform') or '—'} | `{astate}` | `{dec}` | {mk} | "
                f"{_fmt_d_cell(d_proj)} | {_fmt_r_cell(lot.get('repair'))} | "
                f"{_fmt_price_compact(prices)} | `{live_s}` |"
            )
    else:
        lines.append("_Связанных лотов пока нет._")
    lines.append("<!-- auto:vehicle-lots:end -->")

    ext_rounds = ordered_fm["external_history_rounds"]
    if ext_rounds:
        lines.extend([
            "",
            "## Архивная история (внешние лоты)",
            "",
            "| Дата (GMT) | Площадка / лот | Стадия | Ставка | Резерв / BN | Результат | Источники |",
            "|---|---|---|---|---|---|---|",
        ])
        for rd in ext_rounds:
            dt_s = rd.get("gmt_iso") or rd.get("date_iso") or "—"
            au_lot = f"{rd.get('auction') or '?'} `{rd.get('lot_id') or '—'}`"
            bid_s = (
                f"Final {fmt_usd(rd['final_bid_usd'])}"
                if rd.get("final_bid_usd") is not None
                else (f"Pre-bid {fmt_usd(rd['last_prebid_usd'])}" if rd.get("last_prebid_usd") is not None else "—")
            )
            rb = " / ".join(
                p for p in [
                    f"Res {fmt_usd(rd['seller_reserve_usd'])}" if rd.get("seller_reserve_usd") is not None else "",
                    f"BN {fmt_usd(rd['buy_now_usd'])}" if rd.get("buy_now_usd") is not None else "",
                ] if p
            ) or "—"
            srcs = ", ".join(rd.get("sources") or []) or "—"
            lines.append(
                f"| {dt_s} | {au_lot} | {rd.get('stage') or '—'} | {bid_s} | {rb} | {rd.get('result') or '—'} | {srcs} |"
            )

    manual_notes = notes if notes is not None else vehicle_data.get("_notes")
    if manual_notes:
        lines.extend(["", manual_notes.strip()])

    return "\n".join(lines).rstrip() + "\n"


def normalize_media_for_yaml(raw_media: Any) -> dict[str, Any] | None:
    """Normalize a lot `media` block into canonical keys (`thumb_url`, `thumb_fallback_url`, `source`, `resolved_at`)."""
    if not isinstance(raw_media, dict):
        return None
    return {
        "thumb_url": raw_media.get("thumb_url"),
        "thumb_fallback_url": raw_media.get("thumb_fallback_url"),
        "source": raw_media.get("source"),
        "resolved_at": raw_media.get("resolved_at"),
    }


_normalize_media_for_yaml = normalize_media_for_yaml


def render_lot_card(
    lot_data: dict[str, Any],
    vehicle_data: dict[str, Any] | None = None,
    *,
    sibling_lots: list[dict[str, Any]] | None = None,
    notes: str | None = None,
    scoring_cfg: dict[str, Any] | None = None,
) -> str:
    clean = _strip_internal_keys(lot_data)
    lid = str(clean["lot_id"])
    vin = str(clean["vin"]).upper()
    line = str(clean["line"])
    veh = (vehicle_data or {}).get("vehicle") or {}
    lst = clean.get("listing") or {}

    ordered_fm = {
        "schema_version": SCHEMA_VERSION,
        "entity": "lot",
        "lot_id": lid,
        "vin": vin,
        "line": line,
        "platform": clean.get("platform"),
        "url": clean.get("url"),
        "first_seen_at": clean.get("first_seen_at"),
        "last_seen_at": clean.get("last_seen_at"),
        "first_snapshot": clean.get("first_snapshot"),
        "auction_state": clean.get("auction_state") or "upcoming",
        "decision": clean.get("decision") or "new",
        "decision_reason": clean.get("decision_reason"),
        "decision_at": clean.get("decision_at"),
        "v_limit_usd": clean.get("v_limit_usd"),
        "counteroffer_usd": clean.get("counteroffer_usd"),
        "listing": {
            "mileage_k": lst.get("mileage_k"),
            "mileage_conf": lst.get("mileage_conf"),
            "odometer_status": lst.get("odometer_status"),
            "seller": lst.get("seller"),
            "seller_approved": lst.get("seller_approved"),
            "seller_status": lst.get("seller_status"),
            "sale_doc": lst.get("sale_doc"),
            "export_ok": lst.get("export_ok"),
            "location": lst.get("location"),
            "damage": lst.get("damage"),
            "secondary_damage": lst.get("secondary_damage"),
            "secondary_checked": bool(lst.get("secondary_checked", False)),
            "vehicle_status": lst.get("vehicle_status"),
            "airbags": lst.get("airbags"),
            "keys": lst.get("keys"),
            "est_min_usd": lst.get("est_min_usd"),
            "est_max_usd": lst.get("est_max_usd"),
            "auction_start_gmt": lst.get("auction_start_gmt"),
            "current_bid_usd": lst.get("current_bid_usd"),
            "buy_now_usd": lst.get("buy_now_usd"),
            "open_questions": list(lst.get("open_questions") or []),
        },
        "media": _normalize_media_for_yaml(clean.get("media")),
        "history": clean.get("history"),
        "repair": clean.get("repair"),
        "value": clean.get("value"),
    }

    td = _trim_display(veh)
    title_car = f"{veh.get('year') or '?'} {veh.get('make') or ''} {veh.get('model') or ''} {td}".replace("  ", " ").strip()
    lines = [
        "---",
        dump_yaml(ordered_fm).rstrip("\n"),
        "---",
        "",
        f"# {title_car} — Лот {lid}",
        "",
        f"Автомобиль (SSOT): [`{vin}`](../../vehicles/{line}/{vin}.md) | Площадка: [{clean.get('platform') or '?'} `{lid}`]({clean.get('url') or '#'})",
    ]

    # Relist notice if sibling lots exist for the same VIN
    others = [s for s in (sibling_lots or []) if s.get("lot_id") != lid]
    if others:
        parts = []
        for s in sorted(others, key=lambda x: str(x.get("first_seen_at") or "")):
            s_id = s["lot_id"]
            s_line = s.get("line") or line
            s_dec = s.get("decision") or "new"
            s_reas = f" — {s['decision_reason']}" if s.get("decision_reason") else ""
            parts.append(f"[`{s_id}`](../../lots/{s_line}/{s_id}.md) (`{s.get('auction_state')}`, `{s_dec}`{s_reas})")
        lines.extend(["", f"> **Повторное выставление VIN (`relist`):** другие лоты этого автомобиля: {', '.join(parts)}."])

    # Status & Decision block
    dec_display = f"`{ordered_fm['decision']}`"
    if ordered_fm.get("decision_reason"):
        dec_display += f" — {ordered_fm['decision_reason']}"
    astate_display = f"`{ordered_fm['auction_state']}`"
    if ordered_fm["auction_state"] == "counteroffer" and ordered_fm.get("counteroffer_usd") is not None:
        astate_display += f" (**{fmt_usd(ordered_fm['counteroffer_usd'])}**)"

    lines.extend([
        "",
        "## Статус и решение",
        "",
        "| Поле | Значение |",
        "|---|---|",
        f"| Состояние торгов (`auction_state`) | {astate_display} |",
        f"| Решение владельца (`decision`) | {dec_display} |",
        f"| Лимит ставки (`v_limit_usd`) | {fmt_usd(ordered_fm.get('v_limit_usd'))} |",
        f"| Впервые / последний раз в выдаче | `{ordered_fm.get('first_seen_at') or '—'}` / `{ordered_fm.get('last_seen_at') or '—'}` |",
    ])

    # Listing table
    est_s = (
        f"{fmt_usd(lst.get('est_min_usd'))} – {fmt_usd(lst.get('est_max_usd'))}"
        if (lst.get("est_min_usd") is not None and lst.get("est_max_usd") is not None)
        else "—"
    )
    exp_s = "yes" if lst.get("export_ok") is True else ("no" if lst.get("export_ok") is False else "?")
    mk_s = f"{lst['mileage_k']}k mi" if lst.get("mileage_k") is not None else "—"
    if lst.get("mileage_conf") is not None:
        mk_s += f" (уверенность {lst['mileage_conf']}%)"
    if lst.get("odometer_status"):
        mk_s += f" [{lst['odometer_status']}]"

    lines.extend([
        "",
        "## Выставление (`bid.cars`)",
        "",
        "| Параметр | Значение |",
        "|---|---|",
        f"| Площадка / Локация | {ordered_fm.get('platform') or '—'} / {lst.get('location') or '—'} |",
        f"| Пробег | {mk_s} |",
        f"| Продавец | {lst.get('seller') or '—'} (`{lst.get('seller_status') or 'unverified'}`) |",
        f"| Документ / Экспорт | {lst.get('sale_doc') or '—'} (`export_ok: {exp_s}`) |",
        f"| Повреждения (основное / вторичное) | {str(lst.get('damage') or '—').replace('|', r'\\|')} / {str(lst.get('secondary_damage') or ('не проверено' if not lst.get('secondary_checked') else 'None')).replace('|', r'\\|')} |",
        f"| Состояние / Подушки / Ключи | {lst.get('vehicle_status') or '—'} / {lst.get('airbags') or '—'} / {lst.get('keys') or '—'} |",
        f"| Оценка (`bid.cars`) | {est_s} |",
        f"| Ставка / Buy Now (выдача) | {fmt_usd(lst.get('current_bid_usd'))} / {fmt_usd(lst.get('buy_now_usd'))} |",
        f"| Торги по выдаче (GMT) | `{lst.get('auction_start_gmt') or 'TBD'}` |",
    ])

    # History section
    hist = ordered_fm.get("history")
    if isinstance(hist, dict):
        cur_r = hist.get("current_resolved") or {}
        lines.extend([
            "",
            "## История торгов (`HISTORY.md`)",
            "",
            f"Последняя проверка: `{hist.get('last_checked_at') or '—'}` | Тип продажи: `{cur_r.get('sale_type') or hist.get('sale_type') or 'Unknown'}` | Статус: `{cur_r.get('status') or hist.get('latest_status') or '—'}`.",
            "",
            "| Current Bid | Seller Reserve | Buy Now | Timed (GMT) | Live (GMT) |",
            "|---|---|---|---|---|",
            f"| {fmt_usd(cur_r.get('current_bid_usd'))} | {fmt_usd(cur_r.get('seller_reserve_usd'))} | {fmt_usd(cur_r.get('buy_now_usd'))} | `{cur_r.get('timed_at_gmt') or '—'}` | `{cur_r.get('live_at_gmt') or 'TBD'}` |",
        ])
        rounds = hist.get("rounds") or []
        if rounds:
            lines.extend([
                "",
                "| Дата (GMT) | Стадия | Ставка | Резерв / BN | Результат | Достоверность / источники |",
                "|---|---|---|---|---|---|",
            ])
            for rd in rounds:
                dt_s = rd.get("gmt_iso") or rd.get("date_iso") or "—"
                bid_s = (
                    f"Final {fmt_usd(rd['final_bid_usd'])}"
                    if rd.get("final_bid_usd") is not None
                    else (f"Pre-bid {fmt_usd(rd['last_prebid_usd'])}" if rd.get("last_prebid_usd") is not None else "—")
                )
                rb = " / ".join(
                    p for p in [
                        f"Res {fmt_usd(rd['seller_reserve_usd'])}" if rd.get("seller_reserve_usd") is not None else "",
                        f"BN {fmt_usd(rd['buy_now_usd'])}" if rd.get("buy_now_usd") is not None else "",
                    ] if p
                ) or "—"
                ver = rd.get("result_verification") or "—"
                srcs = ", ".join(rd.get("sources") or [])
                lines.append(
                    f"| `{dt_s}` | {rd.get('stage') or '—'} | {bid_s} | {rb} | {rd.get('result') or '—'} | {ver}" + (f" ({srcs})" if srcs else "") + " |"
                )
        srcs_list = hist.get("sources")
        if isinstance(srcs_list, list):
            chip_links = [
                f"[{s.get('name') or s.get('id')}]({s['url']})"
                for s in srcs_list
                if isinstance(s, dict) and s.get("url")
            ]
            if chip_links:
                lines.extend([
                    "",
                    "**Источники истории:** " + " · ".join(chip_links),
                ])
        else:
            cov = hist.get("coverage") or {}
            if cov:
                lines.extend([
                    "",
                    "**Опрошенные источники:** " + ", ".join(f"`{k}`: {v}" for k, v in sorted(cov.items())),
                ])

    # Desire section (D — pure derived projection from vehicle + listing.mileage_k + rules/scoring.yaml)
    des = compute_lot_desire(vehicle_data, ordered_fm, scoring_cfg)
    if isinstance(des, dict):
        comp = des.get("components") or {}
        d_val = (
            f"**{des['d_display']:.1f}** / 100"
            if not des.get("provisional") and des.get("d_display") is not None
            else f"**[{des.get('d_min')} .. {des.get('d_max')}]** (`provisional`, нет: `{', '.join(des.get('missing') or [])}`)"
        )
        lines.extend([
            "",
            "## Оценка `DESIRE` (`D`)",
            "",
            f"Итог `D` *(проекция из паспорта и пробега)*: {d_val}.",
            "",
            "| Критерий | `s_trim` | `s_mileage` | `s_engine` |",
            "|---|---:|---:|---:|",
            f"| Балл | {comp.get('trim') if comp.get('trim') is not None else '—'} | {comp.get('mileage') if comp.get('mileage') is not None else '—'} | {comp.get('engine') if comp.get('engine') is not None else '—'} |",
        ])

    # Repair section (R)
    rep = ordered_fm.get("repair")
    if isinstance(rep, dict):
        r_val = (
            f"**{rep['r_display']}**"
            if rep.get("r_display") is not None
            else (f"**[{rep.get('r_min')} .. {rep.get('r_max')}]** (`provisional`)" if rep.get("evaluated") else "визуальный разбор не проведён")
        )
        lines.extend([
            "",
            "## Оценка `REPAIR` (`R`)",
            "",
            f"Расчёт: `{rep.get('evaluated_at') or '—'}` | Итог `R`: {r_val}.",
        ])
        gates = rep.get("gates") or []
        if gates:
            lines.append("")
            lines.append("**Гейты:**")
            for g in gates:
                lines.append(f"- `[{g.get('severity')}]` `{g.get('code')}`: {g.get('message')}")
        dash = rep.get("dashboard") or {}
        if dash.get("evaluated"):
            w_s = ", ".join(f"`{w}`" for w in (dash.get("warnings") or [])) or "ламп нет"
            lines.append("")
            lines.append(f"**Приборка:** зажигание `{dash.get('ignition_state')}`, лампы: {w_s}" + (f", одометр: `{dash['odometer_photo_mi']:,} mi`" if dash.get("odometer_photo_mi") else "") + ".")
            if dash.get("notes"):
                lines.append(f"> {dash['notes']}")
        bmap = rep.get("body_map") or {}
        if bmap.get("evaluated"):
            lines.append("")
            lines.append(
                f"**Карта кузова:** осмотрено `{bmap.get('visible_elements')}` элементов — "
                f"целых `{bmap.get('intact')}`, косметика `{bmap.get('cosmetic')}`, "
                f"деформация `{bmap.get('deformed')}`, отсутств./разруш. `{bmap.get('missing_or_destroyed')}` "
                f"(тяжёлых: `{bmap.get('severe_ratio_pct')}%`)."
            )
        scores = rep.get("scores") or {}
        if scores and rep.get("evaluated"):
            lines.extend([
                "",
                "| Узел | Балл | Обоснование |",
                "|---|---:|---|",
            ])
            for crit, info in scores.items():
                lines.append(f"| `{crit}` | `{info.get('score')}` | {info.get('reason') or '—'} |")

    # Value section (V)
    val = ordered_fm.get("value")
    if isinstance(val, dict):
        log = val.get("logistics") or {}
        cus = val.get("customs") or {}
        fees = val.get("fees_at_ref_bid") or {}
        lines.extend([
            "",
            "## Оценка `VALUE` (`V`, Грузия)",
            "",
            f"Расчёт: `{val.get('evaluated_at') or '—'}` | Статус: `{val.get('status')}` | Курс: `{val.get('gel_per_usd')} ₾/$`.",
            "",
            "| Статья | USD | Примечание |",
            "|---|---:|---|",
            f"| Логистика США → Грузия | {fmt_usd(log.get('total_logistics_usd'))} | {log.get('export_port_label') or '—'} (inland {fmt_usd(log.get('inland_usd'))} + море {fmt_usd(log.get('ocean_freight_usd') if log.get('ocean_freight_usd') is not None else log.get('ocean_suv_usd'))} + порт {fmt_usd(log.get('port_unloading_georgia_usd'))} + страх. {fmt_usd(log.get('insurance_usd'))}) |",
            f"| Растаможка Грузии | {fmt_usd(cus.get('total_usd'))} | вып. `{cus.get('manufacture_year')}`, декл. `{cus.get('declaration_year')}`, акциз `{cus.get('excise_rate_gel_per_cc')} ₾/см³` |",
        ])
        if fees:
            lines.append(
                f"| Сборы + брокер при `{val.get('reference_bid_label')}` ({fmt_usd(val.get('reference_bid_usd'))}) | {fmt_usd(fees.get('total_fees_usd'))} | аукцион {fmt_usd(fees.get('auction_fees_usd'))} + брокер {fmt_usd(fees.get('broker_fee_usd'))} |"
            )
        if val.get("landed_before_repair_usd") is not None:
            lines.append(f"| **Итого в Грузии до ремонта** | **{fmt_usd(val['landed_before_repair_usd'])}** | `bid + fees + logistics + customs` |")
        if val.get("customs_2020_penalty_usd"):
            lines.append(f"| ⚠ Риск выпуска `2020` (MY2021) | `+{fmt_usd(val['customs_2020_penalty_usd'])}` | проверить наклейку в проёме двери |")
        if val.get("effective_market_value_usd") is not None:
            lines.append(f"| Рынок Грузии (`effective_market_value`) | {fmt_usd(val['effective_market_value_usd'])} | tier `{val.get('market_vin_tier') or '—'}` ({val.get('market_source') or '—'}) |")

        scenarios = val.get("scenarios") or {}
        b_max = val.get("b_max") or {}
        if scenarios:
            lines.extend([
                "",
                "| Сценарий ремонта | Ремонт + буфер | All-in `C(b)` | Выгода | `b_max` (0% / 15% / 20%) |",
                "|---|---:|---:|---:|---|",
            ])
            for sname in ("expected", "high"):
                if sname not in scenarios:
                    continue
                sc = scenarios[sname]
                bm = b_max.get(sname) or {}
                bm_s = f"{fmt_usd(bm.get('parity_0pct'))} / {fmt_usd(bm.get('discount_15pct'))} / {fmt_usd(bm.get('discount_20pct'))}"
                t_lim = bm.get("target_all_in") if bm.get("target_all_in") is not None else bm.get("v_limit")
                if t_lim is not None:
                    bm_s += f" (target: {fmt_usd(t_lim)})"
                eq_s = f"{fmt_signed_usd(sc.get('equity_usd'))} ({sc['discount_pct']}%)" if sc.get("equity_usd") is not None else "—"
                lines.append(
                    f"| `{sname}` | {fmt_usd(sc.get('repair_usd'))} + {fmt_usd(sc.get('buffer_usd'))} | {fmt_usd(sc.get('total_cost_at_ref_bid_usd'))} | {eq_s} | {bm_s} |"
                )

    # Open questions (aggregated purely from domains + passport/staleness projections)
    w_by_dom = collect_lot_warnings(ordered_fm, vehicle_data, scoring_cfg)
    oq = flatten_open_questions(w_by_dom, include_history_and_repair=True)
    lines.extend(["", "## Открытые вопросы", ""])
    if oq:
        for q in oq:
            lines.append(f"- {q}")
    else:
        lines.append("_Открытых вопросов нет._")

    manual_notes = notes if notes is not None else lot_data.get("_notes")
    if manual_notes:
        lines.extend(["", manual_notes.strip()])

    return "\n".join(lines).rstrip() + "\n"


class CardRenderer:
    """Repo-bound SSOT card renderer encapsulating `rules/scoring.yaml` loading for callers like MONITOR."""

    def __init__(self, repo_root: Path) -> None:
        self._repo_root = Path(repo_root)
        self._scoring_cfg = load_scoring_config(self._repo_root)

    def render_vehicle(
        self,
        vehicle_data: dict[str, Any],
        related_lots: list[dict[str, Any]],
        *,
        notes: str | None = None,
    ) -> str:
        eff_notes = notes if notes is not None else vehicle_data.get("_notes")
        if eff_notes is None:
            path = vehicle_card_path(self._repo_root, str(vehicle_data["line"]), str(vehicle_data["vin"]))
            if path.exists():
                _, old_body = parse_card_text(path.read_text(encoding="utf-8"))
                eff_notes = _extract_manual_notes(old_body)
        return render_vehicle_card(vehicle_data, related_lots, notes=eff_notes, scoring_cfg=self._scoring_cfg)

    def render_lot(
        self,
        lot_data: dict[str, Any],
        vehicle_data: dict[str, Any] | None = None,
        *,
        sibling_lots: list[dict[str, Any]] | None = None,
        notes: str | None = None,
    ) -> str:
        eff_notes = notes if notes is not None else lot_data.get("_notes")
        if eff_notes is None:
            path = lot_card_path(self._repo_root, str(lot_data["line"]), str(lot_data["lot_id"]))
            if path.exists():
                _, old_body = parse_card_text(path.read_text(encoding="utf-8"))
                eff_notes = _extract_manual_notes(old_body)
        return render_lot_card(
            lot_data,
            vehicle_data,
            sibling_lots=sibling_lots,
            notes=eff_notes,
            scoring_cfg=self._scoring_cfg,
        )


def save_vehicle_card(
    repo_root: Path,
    vehicle_data: dict[str, Any],
    related_lots: list[dict[str, Any]],
    *,
    scoring_cfg: dict[str, Any] | None = None,
) -> Path:
    path = vehicle_card_path(repo_root, str(vehicle_data["line"]), str(vehicle_data["vin"]))
    path.parent.mkdir(parents=True, exist_ok=True)
    notes = vehicle_data.get("_notes")
    if notes is None and path.exists():
        _, old_body = parse_card_text(path.read_text(encoding="utf-8"))
        notes = _extract_manual_notes(old_body)
    scfg = scoring_cfg if scoring_cfg is not None else load_scoring_config(repo_root)
    text = render_vehicle_card(vehicle_data, related_lots, notes=notes, scoring_cfg=scfg)
    path.write_text(text, encoding="utf-8", newline="\n")
    return path


def save_lot_card(
    repo_root: Path,
    lot_data: dict[str, Any],
    vehicle_data: dict[str, Any] | None = None,
    *,
    sibling_lots: list[dict[str, Any]] | None = None,
    scoring_cfg: dict[str, Any] | None = None,
) -> Path:
    path = lot_card_path(repo_root, str(lot_data["line"]), str(lot_data["lot_id"]))
    path.parent.mkdir(parents=True, exist_ok=True)
    notes = lot_data.get("_notes")
    if notes is None and path.exists():
        _, old_body = parse_card_text(path.read_text(encoding="utf-8"))
        notes = _extract_manual_notes(old_body)
    scfg = scoring_cfg if scoring_cfg is not None else load_scoring_config(repo_root)
    text = render_lot_card(lot_data, vehicle_data, sibling_lots=sibling_lots, notes=notes, scoring_cfg=scfg)
    path.write_text(text, encoding="utf-8", newline="\n")
    return path


def rerender_lots_for_vin(
    repo_root: Path,
    vin: str,
    *,
    vehicles: dict[str, dict[str, Any]] | None = None,
    lots_by_vin: dict[str, list[dict[str, Any]]] | None = None,
    scoring_cfg: dict[str, Any] | None = None,
) -> list[str]:
    """Re-render Markdown bodies of all lots linked to `vin` without mutating any lot YAML fields."""
    vin_u = str(vin).upper()
    v_map = vehicles if vehicles is not None else load_all_vehicles(repo_root)
    if lots_by_vin is None:
        all_lots = load_all_lots(repo_root)
        grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for lot in all_lots.values():
            grouped[str(lot["vin"]).upper()].append(lot)
        siblings = grouped.get(vin_u, [])
    else:
        siblings = lots_by_vin.get(vin_u, [])

    scfg = scoring_cfg if scoring_cfg is not None else load_scoring_config(repo_root)
    vdata = v_map.get(vin_u)
    rerendered: list[str] = []
    for lot in siblings:
        lid = str(lot["lot_id"])
        path = lot_card_path(repo_root, str(lot["line"]), lid)
        old_text = path.read_text(encoding="utf-8") if path.exists() else ""
        notes = lot.get("_notes")
        if notes is None and old_text:
            _, old_body = parse_card_text(old_text)
            notes = _extract_manual_notes(old_body)
        new_text = render_lot_card(lot, vdata, sibling_lots=siblings, notes=notes, scoring_cfg=scfg)
        if new_text != old_text:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(new_text, encoding="utf-8", newline="\n")
            rerendered.append(lid)
    return rerendered


def sync_all_vehicle_backlinks(repo_root: Path, *, modified_files: set[str] | None = None) -> int:
    """Ensure every vehicle card's auto-generated ## Лоты table matches registry/lots/."""
    vehicles = load_all_vehicles(repo_root)
    lots = load_all_lots(repo_root)
    scfg = load_scoring_config(repo_root)
    lots_by_vin: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for lot in lots.values():
        lots_by_vin[str(lot["vin"]).upper()].append(lot)

    updated = 0
    for vin, vdata in sorted(vehicles.items()):
        path = vehicle_card_path(repo_root, str(vdata["line"]), vin)
        new_text = render_vehicle_card(vdata, lots_by_vin.get(vin, []), notes=vdata.get("_notes"), scoring_cfg=scfg)
        old_text = path.read_text(encoding="utf-8") if path.exists() else ""
        if new_text != old_text:
            path.write_text(new_text, encoding="utf-8", newline="\n")
            updated += 1
            if modified_files is not None:
                modified_files.add(path.relative_to(repo_root).as_posix())
    return updated


_HEX_SHA_RE = re.compile(r"^[0-9a-fA-F]{40,64}$")


def read_git_head_sha(repo_root: Path) -> str | None:
    """Read HEAD commit SHA directly from `.git` metadata without invoking subprocess."""
    try:
        dot_git = repo_root / ".git"
        if dot_git.is_dir():
            git_dir = dot_git
            common_dir = dot_git
        elif dot_git.is_file():
            first_line = dot_git.read_text(encoding="utf-8", errors="replace").splitlines()[0].strip()
            if not first_line.lower().startswith("gitdir:"):
                return None
            raw_gd = first_line.split(":", 1)[1].strip()
            gd_path = Path(raw_gd)
            git_dir = gd_path if gd_path.is_absolute() else (repo_root / gd_path).resolve()
            common_dir = git_dir
            commondir_file = git_dir / "commondir"
            if commondir_file.is_file():
                raw_cd = commondir_file.read_text(encoding="utf-8", errors="replace").strip()
                if raw_cd:
                    cd_path = Path(raw_cd)
                    common_dir = cd_path if cd_path.is_absolute() else (git_dir / cd_path).resolve()
        else:
            return None

        head_file = git_dir / "HEAD"
        if not head_file.is_file():
            return None
        head_text = head_file.read_text(encoding="utf-8", errors="replace").strip()
        if not head_text:
            return None

        if head_text.lower().startswith("ref:"):
            ref_name = head_text.split(":", 1)[1].strip()
            if not ref_name:
                return None
            for base_dir in (git_dir, common_dir):
                ref_file = base_dir / ref_name
                if ref_file.is_file():
                    sha = ref_file.read_text(encoding="utf-8", errors="replace").strip()
                    if _HEX_SHA_RE.fullmatch(sha):
                        return sha.lower()
            for base_dir in (common_dir, git_dir):
                packed = base_dir / "packed-refs"
                if packed.is_file():
                    for line in packed.read_text(encoding="utf-8", errors="replace").splitlines():
                        s = line.strip()
                        if not s or s.startswith("#") or s.startswith("^"):
                            continue
                        parts = s.split(None, 1)
                        if len(parts) == 2 and parts[1].strip() == ref_name and _HEX_SHA_RE.fullmatch(parts[0]):
                            return parts[0].lower()
            return None

        if _HEX_SHA_RE.fullmatch(head_text):
            return head_text.lower()
    except Exception:
        pass
    return None


_git_head_sha = read_git_head_sha


BATCH_ALLOWED_KEYS = frozenset({
    "lot_id",
    "decision",
    "auction_state",
    "reason",
    "v_limit",
    "v_limit_usd",
    "counteroffer",
    "counteroffer_usd",
    "force",
})
_BATCH_ALLOWED_KEYS = BATCH_ALLOWED_KEYS
BATCH_MAX_ITEMS = 100
_BATCH_MAX_ITEMS = BATCH_MAX_ITEMS


def apply_decision_batch(
    repo_root: Path,
    raw_payload: Any,
    *,
    now: str | None = None,
    modified_files: set[str] | None = None,
) -> tuple[bool, list[dict[str, Any]], str | None]:
    """Atomically validate and apply a JSON object or list of owner decision updates.

    Returns (ok, changed_records, error_message). If any item fails validation,
    NO files are written to disk.
    """
    if isinstance(raw_payload, dict):
        items = [raw_payload]
    elif isinstance(raw_payload, list):
        items = raw_payload
    else:
        return False, [], "Payload must be a JSON object or array of objects"

    if not items:
        return False, [], "Batch is empty"
    if len(items) > _BATCH_MAX_ITEMS:
        return False, [], f"Batch exceeds maximum allowed size ({_BATCH_MAX_ITEMS})"

    vehicles = load_all_vehicles(repo_root)
    lots = load_all_lots(repo_root)
    lots_by_vin: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for lot in lots.values():
        lots_by_vin[str(lot["vin"]).upper()].append(lot)

    # Phase 1: Validate every item in memory on a working copy (atomic all-or-nothing)
    ts = now or utc_now_iso()
    working: dict[str, dict[str, Any]] = {}
    planned_changes: list[dict[str, Any]] = []

    for idx, item in enumerate(items):
        if not isinstance(item, dict):
            return False, [], f"Item #{idx}: must be a JSON object"
        unknown_keys = sorted(set(item.keys()) - _BATCH_ALLOWED_KEYS)
        if unknown_keys:
            return False, [], f"Item #{idx}: unknown key(s): {', '.join(unknown_keys)}"

        lid = str(item.get("lot_id") or "").strip()
        if not lid or not LOT_ID_RE.fullmatch(lid):
            return False, [], f"Item #{idx}: invalid or missing lot_id `{lid}`"
        if lid not in lots:
            return False, [], f"Item #{idx}: lot not found in registry/lots/: {lid}"

        has_mutation = any(
            k in item for k in ("decision", "auction_state", "reason", "v_limit", "v_limit_usd", "counteroffer", "counteroffer_usd")
        )
        if not has_mutation:
            return False, [], f"Item #{idx} ({lid}): no decision/auction_state/reason/v_limit/counteroffer fields specified"

        if "v_limit" in item and "v_limit_usd" in item:
            return False, [], f"Item #{idx} ({lid}): specify only one of v_limit or v_limit_usd"
        if "counteroffer" in item and "counteroffer_usd" in item:
            return False, [], f"Item #{idx} ({lid}): specify only one of counteroffer or counteroffer_usd"

        lot_copy = working.get(lid)
        if lot_copy is None:
            lot_copy = json.loads(json.dumps(lots[lid]))
            working[lid] = lot_copy

        ok_item, rec, err_item = apply_owner_decision(lot_copy, item, now=ts)
        if not ok_item or rec is None:
            return False, [], f"Item #{idx} ({lid}): {err_item}"
        planned_changes.append(rec)

    # Phase 2: All items valid — persist to SSOT cards
    scoring_cfg = load_scoring_config(repo_root)
    affected_vins: set[str] = set()
    for lid, updated_lot in working.items():
        orig_notes = lots[lid].get("_notes")
        vin = str(updated_lot["vin"]).upper()
        lots[lid] = updated_lot
        lots[lid]["_notes"] = orig_notes
        lots_by_vin[vin] = [updated_lot if s["lot_id"] == lid else s for s in lots_by_vin[vin]]
        affected_vins.add(vin)

    for lid, updated_lot in working.items():
        vin = str(updated_lot["vin"]).upper()
        lpath = lot_card_path(repo_root, str(updated_lot["line"]), lid)
        old_l = lpath.read_text(encoding="utf-8") if lpath.exists() else None
        save_lot_card(
            repo_root,
            updated_lot,
            vehicles.get(vin),
            sibling_lots=lots_by_vin.get(vin, []),
            scoring_cfg=scoring_cfg,
        )
        if modified_files is not None and lpath.exists() and lpath.read_text(encoding="utf-8") != old_l:
            modified_files.add(lpath.relative_to(repo_root).as_posix())

    for vin in sorted(affected_vins):
        if vin in vehicles:
            vobj = vehicles[vin]
            vpath = vehicle_card_path(repo_root, str(vobj["line"]), vin)
            old_v = vpath.read_text(encoding="utf-8") if vpath.exists() else None
            save_vehicle_card(repo_root, vobj, lots_by_vin.get(vin, []), scoring_cfg=scoring_cfg)
            if modified_files is not None and vpath.exists() and vpath.read_text(encoding="utf-8") != old_v:
                modified_files.add(vpath.relative_to(repo_root).as_posix())

    return True, planned_changes, None


def _decision_commit_subject(changed: list[dict[str, Any]]) -> str:
    lids = list(dict.fromkeys(str(c["lot_id"]) for c in changed))
    head = ", ".join(lids[:5]) + (f" (+{len(lids) - 5})" if len(lids) > 5 else "")
    return f"Decision update: {len(changed)} lot(s)" + (f" [{head}]" if head else "")


def cmd_apply_batch(args: argparse.Namespace) -> int:
    repo_root = Path(args.repo_root).resolve()
    sources_set = sum(bool(x) for x in (args.file, args.env_var, args.stdin))
    if sources_set != 1:
        print("[error] Specify exactly one of --file, --env-var, or --stdin", file=sys.stderr)
        return EXIT_ERROR

    if args.file:
        raw_text = Path(args.file).read_text(encoding="utf-8")
    elif args.env_var:
        raw_text = os.environ.get(args.env_var, "")
        if not raw_text.strip():
            print(f"[error] Environment variable `{args.env_var}` is empty or unset", file=sys.stderr)
            return EXIT_ERROR
    else:
        raw_text = sys.stdin.read()

    try:
        parsed = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        print(f"[error] Invalid JSON payload: {exc}", file=sys.stderr)
        return EXIT_ERROR

    mod_files: set[str] = set()
    ok, changed, err = apply_decision_batch(repo_root, parsed, modified_files=mod_files)
    if not ok:
        print(f"[error] {err}", file=sys.stderr)
        return EXIT_ERROR

    out_payload = {
        "status": "ok",
        "updated_count": len(changed),
        "updated": changed,
        "modified_files": sorted(mod_files),
        "commit_subject": _decision_commit_subject(changed),
        "commit_body": "",
    }
    text = json.dumps(out_payload, ensure_ascii=False, indent=2) + "\n"
    if getattr(args, "out", None):
        out_p = Path(args.out)
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(text, encoding="utf-8", newline="\n")
    print(text, end="")
    return EXIT_OK


# ---------------------------------------------------------------------------
# Subcommands
# ---------------------------------------------------------------------------

def cmd_list_searches(args: argparse.Namespace) -> int:
    repo_root = Path(args.repo_root).resolve()
    searches = load_searches(repo_root)
    items = []
    for sid, cfg in sorted(searches.items()):
        if args.status and cfg.get("status") != args.status:
            continue
        items.append({
            "id": sid,
            "line": cfg.get("line", sid),
            "status": cfg.get("status", "active"),
            "model_rules": cfg.get("model_rules"),
            "suspended_at": cfg.get("suspended_at"),
            "suspended_reason": cfg.get("suspended_reason"),
            "path": cfg.get("_path"),
        })
    print(json.dumps({"searches": items}, ensure_ascii=False, indent=2))
    return EXIT_OK


def cmd_sync_vehicles(args: argparse.Namespace) -> int:
    repo_root = Path(args.repo_root).resolve()
    mod_files: set[str] = set()
    updated = sync_all_vehicle_backlinks(repo_root, modified_files=mod_files)
    out_payload = {
        "status": "ok",
        "updated_count": updated,
        "modified_files": sorted(mod_files),
        "commit_subject": f"Sync vehicle backlinks: {updated} vehicle(s)",
        "commit_body": "",
    }
    text = json.dumps(out_payload, ensure_ascii=False, indent=2) + "\n"
    if getattr(args, "out", None):
        out_p = Path(args.out)
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(text, encoding="utf-8", newline="\n")
    print(text, end="")
    return EXIT_OK


def cmd_decide(args: argparse.Namespace) -> int:
    repo_root = Path(args.repo_root).resolve()
    raw_ids = [t.strip() for t in re.split(r"[,\s]+", args.lot.strip()) if t.strip()]
    if not raw_ids:
        print("[error] No lot_ids provided", file=sys.stderr)
        return EXIT_ERROR

    batch_items: list[dict[str, Any]] = []
    for lid in raw_ids:
        item: dict[str, Any] = {"lot_id": lid}
        if args.decision is not None:
            item["decision"] = args.decision
        if args.auction_state is not None:
            item["auction_state"] = args.auction_state
        if args.reason is not None:
            item["reason"] = args.reason
        if args.v_limit is not None:
            item["v_limit_usd"] = args.v_limit
        if args.counteroffer is not None:
            item["counteroffer_usd"] = args.counteroffer
        if args.force:
            item["force"] = True
        batch_items.append(item)

    mod_files: set[str] = set()
    ok, changed, err = apply_decision_batch(repo_root, batch_items, modified_files=mod_files)
    if not ok:
        print(f"[error] {err}", file=sys.stderr)
        return EXIT_ERROR

    out_payload = {
        "status": "ok",
        "updated_count": len(changed),
        "updated": changed,
        "modified_files": sorted(mod_files),
        "commit_subject": _decision_commit_subject(changed),
        "commit_body": "",
    }
    text = json.dumps(out_payload, ensure_ascii=False, indent=2) + "\n"
    if getattr(args, "out", None):
        out_p = Path(args.out)
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(text, encoding="utf-8", newline="\n")
    print(text, end="")
    return EXIT_OK


def cmd_vehicle_set(args: argparse.Namespace) -> int:
    """Owner CLI (`source="owner"`, rank 80) to update or override vehicle passport facts."""
    repo_root = Path(args.repo_root).resolve()
    vin = str(args.vin or "").strip().upper()
    if not VIN_RE.fullmatch(vin):
        print(f"[error] Invalid VIN: {args.vin!r}", file=sys.stderr)
        return EXIT_ERROR

    vehicles = load_all_vehicles(repo_root)
    vdata = vehicles.get(vin)
    if vdata is None:
        print(f"[error] Vehicle VIN not found in registry/vehicles/: {vin}", file=sys.stderr)
        return EXIT_ERROR

    line = str(vdata.get("line") or "")
    searches = load_searches(repo_root)
    scfg = next((s for s in searches.values() if str(s.get("line") or s["id"]) == line), None)
    mrules: dict[str, Any] | None = None
    if scfg and scfg.get("model_rules"):
        mpath = resolve_model_rules_path(repo_root, str(scfg["model_rules"]))
        if mpath.exists():
            mrules = load_yaml_file(mpath)
    scoring_cfg = load_scoring_config(repo_root)

    facts: dict[str, Any] = {}
    if args.trim is not None:
        facts["trim"] = args.trim
    if args.engine is not None:
        facts["engine"] = args.engine
    if args.body is not None:
        facts["body"] = args.body
    if args.drive is not None:
        facts["drive"] = args.drive
    if args.mfg_year is not None:
        facts["manufacture_year"] = args.mfg_year
    if args.mfg_date is not None:
        facts["manufacture_date_raw"] = args.mfg_date
    if args.packages is not None:
        raw_p = args.packages.strip()
        facts["confirmed_packages"] = [] if not raw_p else [t.strip() for t in re.split(r"[,\s]+", raw_p) if t.strip()]
    if args.sticker_source is not None:
        facts["window_sticker_source"] = args.sticker_source

    if not facts:
        print("[error] Specify at least one field to update (--trim/--engine/--body/--drive/--mfg-year/--mfg-date/--packages/--sticker-source)", file=sys.stderr)
        return EXIT_ERROR

    now = utc_now_iso()
    res = apply_vehicle_facts(
        vdata,
        facts=facts,
        source="owner",
        actor="owner",
        observed_at=now,
        model_rules=mrules,
        search_cfg=scfg,
        scoring_cfg=scoring_cfg,
        lot_id=args.lot_id,
        evidence=args.evidence,
        allow_same_rank_overwrite=True,
        replace_packages=bool(args.replace_packages),
    )

    lots = load_all_lots(repo_root)
    lots_by_vin: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for lobj in lots.values():
        lots_by_vin[str(lobj["vin"]).upper()].append(lobj)

    mod_files: set[str] = set()
    if res["changed"]:
        vpath = vehicle_card_path(repo_root, line, vin)
        old_v = vpath.read_text(encoding="utf-8") if vpath.exists() else None
        save_vehicle_card(repo_root, vdata, lots_by_vin.get(vin, []), scoring_cfg=scoring_cfg)
        if vpath.exists() and vpath.read_text(encoding="utf-8") != old_v:
            mod_files.add(vpath.relative_to(repo_root).as_posix())
        changed_lids = rerender_lots_for_vin(
            repo_root, vin, vehicles=vehicles, lots_by_vin=lots_by_vin, scoring_cfg=scoring_cfg
        )
        for rlid in changed_lids:
            rlot = lots.get(rlid)
            if rlot is not None:
                rpath = lot_card_path(repo_root, str(rlot["line"]), rlid)
                mod_files.add(rpath.relative_to(repo_root).as_posix())

    out_payload = {
        "status": "ok",
        "vin": vin,
        "line": line,
        **res,
        "modified_files": sorted(mod_files),
        "commit_subject": f"Vehicle passport update: {vin}",
        "commit_body": "",
    }
    text = json.dumps(out_payload, ensure_ascii=False, indent=2) + "\n"
    if getattr(args, "out", None):
        out_p = Path(args.out)
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(text, encoding="utf-8", newline="\n")
    print(text, end="")
    return EXIT_OK


def cmd_reconcile(args: argparse.Namespace) -> int:
    repo_root = Path(args.repo_root).resolve()
    searches = load_searches(repo_root)
    if args.search not in searches:
        print(f"[error] Unknown search: {args.search}", file=sys.stderr)
        return EXIT_ERROR
    scfg = searches[args.search]
    line = str(scfg.get("line") or args.search)
    common_rules = load_yaml_file(repo_root / "rules" / "common.yaml")
    vehicles = load_all_vehicles(repo_root)
    lots = load_all_lots(repo_root)

    out_of_criteria: list[dict[str, Any]] = []
    suspended_focus: list[dict[str, Any]] = []
    for lid, lot in sorted(lots.items()):
        if lot.get("line") != line:
            continue
        if lot.get("auction_state") in FINAL_AUCTION_STATES or lot.get("decision") == "rejected":
            continue
        veh = vehicles.get(lot["vin"])
        if scfg.get("status") in ("suspended", "retired") and lot.get("decision") in ("bidding", "watching"):
            suspended_focus.append({"lot_id": lid, "vin": lot["vin"], "decision": lot.get("decision"), "auction_state": lot.get("auction_state")})
        if veh:
            ok, reasons = evaluate_lot_against_search(veh, lot, scfg, common_rules)
            if not ok:
                out_of_criteria.append({
                    "lot_id": lid,
                    "vin": lot["vin"],
                    "decision": lot.get("decision"),
                    "auction_state": lot.get("auction_state"),
                    "reasons": reasons,
                })

    print(json.dumps({
        "search": args.search,
        "status": scfg.get("status"),
        "line": line,
        "suspended_focus_lots": suspended_focus,
        "out_of_criteria_lots": out_of_criteria,
    }, ensure_ascii=False, indent=2))
    return EXIT_OK


def cmd_audit(args: argparse.Namespace) -> int:
    repo_root = Path(args.repo_root).resolve()
    errors: list[str] = []
    warnings: list[str] = []

    searches = load_searches(repo_root)
    scoring_cfg = load_scoring_config(repo_root)
    model_rules_by_line: dict[str, dict[str, Any]] = {}
    search_by_line: dict[str, dict[str, Any]] = {}
    for sid, scfg in sorted(searches.items()):
        st = scfg.get("status")
        if st not in SEARCH_STATUSES:
            errors.append(f"searches/{sid}.yaml: invalid status `{st}` (expected one of {SEARCH_STATUSES})")
        mpath = resolve_model_rules_path(repo_root, str(scfg.get("model_rules") or ""))
        if not mpath.exists():
            errors.append(f"searches/{sid}.yaml: missing model_rules `{scfg.get('model_rules')}`")
        else:
            line_key = str(scfg.get("line") or sid)
            search_by_line.setdefault(line_key, scfg)
            model_rules_by_line[line_key] = load_yaml_file(mpath)

    vehicles: dict[str, dict[str, Any]] = {}
    v_root = repo_root / "registry" / "vehicles"
    if v_root.exists():
        for md in sorted(v_root.rglob("*.md")):
            rel = md.relative_to(repo_root).as_posix()
            try:
                data, _ = parse_card_text(md.read_text(encoding="utf-8"))
            except Exception as exc:
                errors.append(f"{rel}: parse error: {exc}")
                continue
            if data.get("schema_version") != SCHEMA_VERSION:
                errors.append(f"{rel}: schema_version must be `{SCHEMA_VERSION}`, got `{data.get('schema_version')}`")
            extra_v_root = sorted(set(data.keys()) - VEHICLE_ROOT_KEYS_V3)
            if extra_v_root:
                errors.append(f"{rel}: unexpected vehicle root key(s): {extra_v_root}")
            missing_v_root = sorted(VEHICLE_ROOT_KEYS_V3 - set(data.keys()))
            if missing_v_root:
                errors.append(f"{rel}: missing vehicle root key(s): {missing_v_root}")

            vin = str(data.get("vin") or "").upper()
            line = str(data.get("line") or "")
            if data.get("entity") != "vehicle":
                errors.append(f"{rel}: entity must be `vehicle`")
            if not VIN_RE.fullmatch(vin):
                errors.append(f"{rel}: invalid VIN `{vin}`")
            if md.stem.upper() != vin or md.parent.name != line:
                errors.append(f"{rel}: path does not match line=`{line}` / vin=`{vin}`")

            veh = data.get("vehicle")
            if not isinstance(veh, dict):
                errors.append(f"{rel}: `vehicle` must be a mapping")
            else:
                extra_vb = sorted(set(veh.keys()) - VEHICLE_BLOCK_KEYS_V3)
                if extra_vb:
                    errors.append(f"{rel}: unexpected vehicle.* key(s): {extra_vb}")

                my = veh.get("year")
                mfg = veh.get("manufacture_year")
                mfg_raw = veh.get("manufacture_date_raw")
                if mfg is not None:
                    if not isinstance(mfg, int) or isinstance(mfg, bool):
                        errors.append(f"{rel}: vehicle.manufacture_year must be an integer, got `{mfg!r}`")
                    else:
                        if my is not None and not (int(my) - 2 <= mfg <= int(my)):
                            errors.append(f"{rel}: vehicle.manufacture_year `{mfg}` out of plausible range for MY{my}")
                        if mfg_raw:
                            try:
                                parse_manufacture_year(mfg, str(mfg_raw))
                            except ValueError as exc:
                                errors.append(f"{rel}: {exc}")

                raw_trim = veh.get("trim")
                mrules = model_rules_by_line.get(line)
                scfg = search_by_line.get(line)
                if raw_trim not in (None, "", "unknown") and mrules is not None:
                    allowed = allowed_trims_for_line(mrules, scfg)
                    if allowed and str(raw_trim).strip().lower() not in allowed:
                        errors.append(f"{rel}: vehicle.trim `{raw_trim}` not in allowed trims for `{line}`")

                pkgs = veh.get("confirmed_packages")
                if pkgs is not None and not isinstance(pkgs, list):
                    errors.append(f"{rel}: vehicle.confirmed_packages must be a list")
                elif pkgs and scoring_cfg:
                    allowed_pkgs = allowed_packages_for_line(scoring_cfg, line)
                    bad_pkgs = sorted({str(p).strip().lower() for p in pkgs} - allowed_pkgs)
                    if bad_pkgs:
                        errors.append(f"{rel}: invalid vehicle.confirmed_packages {bad_pkgs} for `{line}`")

            prov = data.get("provenance")
            if not isinstance(prov, dict):
                errors.append(f"{rel}: `provenance` must be a mapping")
            else:
                extra_p = sorted(set(prov.keys()) - set(VEHICLE_TRACKED_PROVENANCE_FIELDS))
                if extra_p:
                    errors.append(f"{rel}: unexpected provenance key(s): {extra_p}")
                for pfld, pentry in prov.items():
                    if not isinstance(pentry, dict):
                        errors.append(f"{rel}: provenance.{pfld} must be a mapping")
                        continue
                    extra_pe = sorted(set(pentry.keys()) - PROVENANCE_ENTRY_KEYS_V3)
                    if extra_pe:
                        errors.append(f"{rel}: provenance.{pfld} has unexpected key(s): {extra_pe}")
                    psrc = pentry.get("source")
                    pactor = pentry.get("actor")
                    plot = pentry.get("lot_id")
                    pev = pentry.get("evidence")
                    if psrc not in VEHICLE_VALID_SOURCES:
                        errors.append(f"{rel}: provenance.{pfld}.source invalid: `{psrc}`")
                    if pactor not in VEHICLE_ACTORS:
                        errors.append(f"{rel}: provenance.{pfld}.actor invalid: `{pactor}`")
                    if pactor in VEHICLE_ACTOR_ALLOWED_SOURCES and psrc in VEHICLE_VALID_SOURCES:
                        if psrc not in VEHICLE_ACTOR_ALLOWED_SOURCES[pactor]:
                            errors.append(f"{rel}: provenance.{pfld}: actor `{pactor}` cannot assert source `{psrc}`")
                    if pfld in VEHICLE_FIELD_ALLOWED_SOURCES and psrc in VEHICLE_VALID_SOURCES:
                        if psrc not in VEHICLE_FIELD_ALLOWED_SOURCES[pfld]:
                            errors.append(f"{rel}: provenance.{pfld}: source `{psrc}` not allowed for `{pfld}`")
                    if plot is not None and not LOT_ID_RE.fullmatch(str(plot)):
                        errors.append(f"{rel}: provenance.{pfld}.lot_id invalid: `{plot}`")
                    if psrc in VEHICLE_EVIDENCE_REQUIRED_SOURCES and not (isinstance(pev, str) and pev.strip()):
                        errors.append(f"{rel}: provenance.{pfld}: non-empty evidence required for source `{psrc}`")

                if isinstance(veh, dict):
                    if veh.get("manufacture_year") is not None:
                        mp = prov.get("manufacture_year")
                        if not isinstance(mp, dict) or mp.get("source") not in VEHICLE_FIELD_ALLOWED_SOURCES["manufacture_year"]:
                            errors.append(
                                f"{rel}: vehicle.manufacture_year set without valid provenance.manufacture_year "
                                f"(allowed sources: {sorted(VEHICLE_FIELD_ALLOWED_SOURCES['manufacture_year'])})"
                            )
                    if veh.get("confirmed_packages"):
                        pp = prov.get("confirmed_packages")
                        if not isinstance(pp, dict) or pp.get("source") not in VEHICLE_FIELD_ALLOWED_SOURCES["confirmed_packages"]:
                            errors.append(
                                f"{rel}: vehicle.confirmed_packages non-empty without valid provenance.confirmed_packages "
                                f"(allowed sources: {sorted(VEHICLE_FIELD_ALLOWED_SOURCES['confirmed_packages'])})"
                            )

            if vin in vehicles:
                errors.append(f"Duplicate vehicle VIN `{vin}`")
            vehicles[vin] = data

    lots: dict[str, dict[str, Any]] = {}
    referenced_local_thumbs: set[str] = set()
    l_root = repo_root / "registry" / "lots"
    if l_root.exists():
        for md in sorted(l_root.rglob("*.md")):
            rel = md.relative_to(repo_root).as_posix()
            try:
                data, _ = parse_card_text(md.read_text(encoding="utf-8"))
            except Exception as exc:
                errors.append(f"{rel}: parse error: {exc}")
                continue
            if data.get("schema_version") != SCHEMA_VERSION:
                errors.append(f"{rel}: schema_version must be `{SCHEMA_VERSION}`, got `{data.get('schema_version')}`")
            for legacy_k in ("desire", "open_questions", "iaai_item_id"):
                if legacy_k in data:
                    errors.append(f"{rel}: forbidden legacy root key `{legacy_k}` in schema_version {SCHEMA_VERSION}")
            extra_l_root = sorted(set(data.keys()) - LOT_ROOT_KEYS_V3 - {"desire", "open_questions", "iaai_item_id"})
            if extra_l_root:
                errors.append(f"{rel}: unexpected lot root key(s): {extra_l_root}")
            missing_l_root = sorted(LOT_ROOT_KEYS_V3 - set(data.keys()))
            if missing_l_root:
                errors.append(f"{rel}: missing lot root key(s): {missing_l_root}")

            lid = str(data.get("lot_id") or "")
            vin = str(data.get("vin") or "").upper()
            line = str(data.get("line") or "")
            dec = str(data.get("decision") or "")
            astate = str(data.get("auction_state") or "")
            if data.get("entity") != "lot":
                errors.append(f"{rel}: entity must be `lot`")
            if not LOT_ID_RE.fullmatch(lid):
                errors.append(f"{rel}: invalid lot_id `{lid}`")
            if md.stem != lid or md.parent.name != line:
                errors.append(f"{rel}: path does not match line=`{line}` / lot_id=`{lid}`")
            if dec not in DECISIONS:
                errors.append(f"{rel}: invalid decision `{dec}`")
            if astate not in AUCTION_STATES:
                errors.append(f"{rel}: invalid auction_state `{astate}`")
            if astate in PARTICIPANT_AUCTION_STATES and dec != "bidding":
                errors.append(f"{rel}: participant auction_state `{astate}` requires decision=`bidding`")
            if data.get("counteroffer_usd") is not None and (dec != "bidding" or astate != "counteroffer"):
                errors.append(
                    f"{rel}: counteroffer_usd requires decision=`bidding` and auction_state=`counteroffer`"
                )
            vlim = data.get("v_limit_usd")
            if vlim is not None and (not isinstance(vlim, int) or isinstance(vlim, bool) or vlim <= 0):
                errors.append(f"{rel}: v_limit_usd must be a positive integer or null, got `{vlim!r}`")

            fs_dt = parse_gmt_datetime(data.get("first_seen_at"))
            ls_dt = parse_gmt_datetime(data.get("last_seen_at"))
            if fs_dt is not None and ls_dt is not None and fs_dt[0] > ls_dt[0]:
                errors.append(f"{rel}: first_seen_at ({data.get('first_seen_at')}) > last_seen_at ({data.get('last_seen_at')})")

            if vin not in vehicles:
                errors.append(f"{rel}: orphan lot — missing vehicle card for VIN `{vin}`")
            elif str(vehicles[vin].get("line") or "") != line:
                errors.append(f"{rel}: lot line `{line}` != vehicle line `{vehicles[vin].get('line')}`")

            lst_blk = data.get("listing")
            if not isinstance(lst_blk, dict):
                errors.append(f"{rel}: `listing` must be a mapping")
            else:
                for legacy_tk in ("thumb_url", "thumb_fallback_url"):
                    if legacy_tk in lst_blk:
                        errors.append(f"{rel}: forbidden legacy key `listing.{legacy_tk}` (moved to `lot.media`)")
                extra_lst = sorted(set(lst_blk.keys()) - LISTING_KEYS_V3 - {"thumb_url", "thumb_fallback_url"})
                if extra_lst:
                    errors.append(f"{rel}: unexpected listing key(s): {extra_lst}")
                s_status = lst_blk.get("seller_status")
                if s_status is not None and s_status not in SELLER_STATUSES:
                    errors.append(
                        f"{rel}: listing.seller_status invalid: `{s_status}` (allowed: {SELLER_STATUSES})"
                    )
                loqs = lst_blk.get("open_questions")
                if not isinstance(loqs, list):
                    errors.append(f"{rel}: listing.open_questions must be a list")
                else:
                    for q in loqs:
                        if not isinstance(q, str):
                            errors.append(f"{rel}: listing.open_questions items must be strings")
                            continue
                        for bad_sub in FORBIDDEN_LISTING_OQ_SUBSTRS:
                            if bad_sub in q:
                                errors.append(
                                    f"{rel}: listing.open_questions contains passport/triage warning (`{bad_sub}`): must be derived from vehicle"
                                )

            media_blk = data.get("media")
            for merr in validate_lot_media(
                media_blk,
                lot_id=lid,
                repo_root=repo_root,
                check_local_exists=True,
                check_local_webp=True,
            ):
                errors.append(f"{rel}: {merr}")
            if isinstance(media_blk, dict):
                for tfld in ("thumb_url", "thumb_fallback_url"):
                    tval = media_blk.get(tfld)
                    if isinstance(tval, str) and tval.startswith("thumbs/"):
                        referenced_local_thumbs.add(tval)

            hist_blk = data.get("history")
            if isinstance(hist_blk, dict):
                hid = hist_blk.get("iaai_item_id")
                if hid is not None and (not isinstance(hid, str) or not hid.isdigit()):
                    errors.append(f"{rel}: history.iaai_item_id must be a numeric string or null, got `{hid!r}`")
                if "sources" in hist_blk and hist_blk["sources"] is not None:
                    h_srcs = hist_blk["sources"]
                    if not isinstance(h_srcs, list):
                        errors.append(f"{rel}: history.sources must be a list")
                    else:
                        seen_sids: set[str] = set()
                        for s_item in h_srcs:
                            if not isinstance(s_item, dict):
                                errors.append(f"{rel}: history.sources entry must be a mapping")
                                continue
                            sid = str(s_item.get("id") or "").strip()
                            sname = str(s_item.get("name") or "").strip()
                            surl = str(s_item.get("url") or "").strip()
                            if not sid or not sname or not (surl.startswith("http://") or surl.startswith("https://")):
                                errors.append(f"{rel}: invalid history.sources entry `{s_item}`")
                            elif sid in seen_sids:
                                errors.append(f"{rel}: duplicate history.sources id `{sid}`")
                            else:
                                seen_sids.add(sid)

            if lid in lots:
                errors.append(f"Duplicate lot_id `{lid}`")
            lots[lid] = data

    thumb_dir_errors, thumb_dir_warnings = audit_local_thumbs_dir(
        repo_root,
        referenced_local_thumbs,
        check_webp_bytes=True,
    )
    errors.extend(thumb_dir_errors)
    warnings.extend(thumb_dir_warnings)

    out = {
        "status": "ok" if not errors else "failed",
        "schema_version": SCHEMA_VERSION,
        "searches_count": len(searches),
        "active_searches": sorted(sid for sid, c in searches.items() if c.get("status") == "active"),
        "suspended_searches": sorted(sid for sid, c in searches.items() if c.get("status") == "suspended"),
        "vehicles_count": len(vehicles),
        "lots_count": len(lots),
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
    p = argparse.ArgumentParser(description="Auctioneer SSOT Registry CLI (`core` zone).")
    p.add_argument("--repo-root", default=str(REPO_ROOT_DEFAULT), help="Repository root path")
    sub = p.add_subparsers(dest="command", required=True)

    sp_ls = sub.add_parser("list-searches", help="List searches and their statuses")
    sp_ls.add_argument("--status", choices=list(SEARCH_STATUSES), default=None)
    sp_ls.set_defaults(func=cmd_list_searches)

    sp_sv = sub.add_parser("sync-vehicles", help="Synchronize ## Лоты tables in registry/vehicles/ from registry/lots/")
    sp_sv.add_argument("--out", default=None, help="Optional JSON report output path (consumable by git_sync.py publish --zone core --from-report)")
    sp_sv.set_defaults(func=cmd_sync_vehicles)

    sp_d = sub.add_parser("decide", help="Update owner decision and/or participant auction_state on lot(s)")
    sp_d.add_argument("--lot", required=True, help="Comma/space-separated lot_id(s)")
    sp_d.add_argument("--decision", choices=list(DECISIONS), default=None)
    sp_d.add_argument("--auction-state", choices=list(AUCTION_STATES), default=None)
    sp_d.add_argument("--reason", default=None)
    sp_d.add_argument("--v-limit", type=float, default=None)
    sp_d.add_argument("--counteroffer", type=float, default=None)
    sp_d.add_argument("--force", action="store_true", help="Override transition guard")
    sp_d.add_argument("--out", default=None, help="Optional JSON report output path (consumable by git_sync.py publish --zone core --from-report)")
    sp_d.set_defaults(func=cmd_decide)

    sp_ab = sub.add_parser("apply-batch", help="Atomically validate and apply JSON batch of owner decisions")
    sp_ab.add_argument("--file", default=None, help="Path to JSON file containing decision object or list")
    sp_ab.add_argument("--env-var", default=None, help="Environment variable name holding JSON payload")
    sp_ab.add_argument("--stdin", action="store_true", help="Read JSON payload from stdin")
    sp_ab.add_argument("--out", default=None, help="Optional JSON report output path (consumable by git_sync.py publish --zone core --from-report)")
    sp_ab.set_defaults(func=cmd_apply_batch)

    sp_vs = sub.add_parser("vehicle-set", help="Owner override/update of static vehicle passport facts (source=owner)")
    sp_vs.add_argument("--vin", required=True, help="17-char VIN")
    sp_vs.add_argument("--trim", default=None)
    sp_vs.add_argument("--engine", default=None)
    sp_vs.add_argument("--body", default=None)
    sp_vs.add_argument("--drive", default=None)
    sp_vs.add_argument("--mfg-year", type=int, default=None)
    sp_vs.add_argument("--mfg-date", default=None)
    sp_vs.add_argument("--packages", default=None, help="Comma/space-separated package keys (empty string with --replace-packages clears)")
    sp_vs.add_argument("--replace-packages", action="store_true", help="Replace confirmed_packages instead of union-merging")
    sp_vs.add_argument("--sticker-source", default=None)
    sp_vs.add_argument("--lot-id", default=None, help="Optional lot_id reference for provenance")
    sp_vs.add_argument("--evidence", default=None, help="Optional factual note for provenance")
    sp_vs.add_argument("--out", default=None, help="Optional JSON report output path (consumable by git_sync.py publish --zone core --from-report)")
    sp_vs.set_defaults(func=cmd_vehicle_set)

    sp_r = sub.add_parser("reconcile", help="Report lots outside current search criteria or under suspended search")
    sp_r.add_argument("--search", required=True)
    sp_r.set_defaults(func=cmd_reconcile)

    sp_a = sub.add_parser("audit", help="Audit searches and registry SSOT integrity")
    sp_a.set_defaults(func=cmd_audit)

    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except Exception as exc:
        print(f"[error] {type(exc).__name__}: {exc}", file=sys.stderr)
        return EXIT_ERROR


if __name__ == "__main__":
    raise SystemExit(main())
