#!/usr/bin/env python3
"""SSOT Registry core, hypothesis lifecycle, owner decisions, and BOARD.md generator.

Entities (strict 3NF separation in main, zero PRs / zero lot/* branches):
  - Searches (hypotheses): searches/<id>.yaml (status: draft | active | suspended | retired)
  - Vehicles (static VIN): registry/vehicles/<line>/<VIN>.md
  - Lots (auction listings): registry/lots/<line>/<lot_id>.md (foreign key: vin)
  - Generated board: BOARD.md (always rebuilt from searches/ + registry/)

Subcommands:
  list-searches   List all searches and their lifecycle statuses.
  board           Synchronize vehicle back-link tables and regenerate BOARD.md.
  export-json     Export unified SSOT JSON bundle (data.json) for GitHub Pages / web UI.
  decide          Record owner decision and/or participant auction_state on lot(s).
  apply-batch     Atomically validate and apply JSON batch of owner decisions (for CI/UI).
  reconcile       Report lots out of current search criteria or under suspended searches.
  audit           Validate searches, vehicles, lots, foreign keys, and enum invariants.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT_DEFAULT = SCRIPT_DIR.parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from mini_yaml import dump_yaml, load_yaml_file, load_yaml_text  # noqa: E402

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_AUDIT_FAIL = 5

VIN_RE = re.compile(r"^[A-HJ-NPR-Z0-9]{17}$")
LOT_ID_RE = re.compile(r"^[01]-\d+$")
FRONTMATTER_RE = re.compile(r"^---\r?\n(.*?)\r?\n---\r?\n?", re.S)
NOTES_SECTION_RE = re.compile(r"(^## Заметки\b.*)", re.M | re.S)

SEARCH_STATUSES = ("draft", "active", "suspended", "retired")
DECISIONS = ("new", "watching", "bidding", "rejected")
PUBLIC_AUCTION_STATES = ("upcoming", "live", "pending_result", "not_sold", "sold", "disappeared")
PARTICIPANT_AUCTION_STATES = ("counteroffer", "refused", "won")
AUCTION_STATES = PUBLIC_AUCTION_STATES + PARTICIPANT_AUCTION_STATES
FINAL_AUCTION_STATES = ("sold", "won")

ALLOWED_DECISION_TRANSITIONS: dict[str, set[str]] = {
    "new": {"new", "watching", "bidding", "rejected"},
    "watching": {"watching", "bidding", "rejected", "new"},
    "bidding": {"bidding", "watching", "rejected"},
    "rejected": {"rejected", "watching", "bidding", "new"},
}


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
    reasons: list[str] = []
    veh = vehicle_data.get("vehicle") or {}
    lst = lot_data.get("listing") or {}

    if str(vehicle_data.get("line") or "") != str(search_cfg.get("line") or search_cfg.get("id") or ""):
        reasons.append(f"line_mismatch:{vehicle_data.get('line')}")
        return False, reasons

    site_cfg = search_cfg.get("site") or {}
    year = veh.get("year")
    yr_range = site_cfg.get("year")
    if yr_range and year is not None:
        if not (int(yr_range[0]) <= int(year) <= int(yr_range[1])):
            reasons.append(f"year_out_of_range:{year}")

    odo_range = site_cfg.get("odometer_mi")
    mk = lst.get("mileage_k")
    if odo_range and mk is not None:
        max_k = int(odo_range[1]) // 1000
        if float(mk) > max_k:
            reasons.append(f"mileage_over_max:{mk}k")

    body_cfg = search_cfg.get("body") or {}
    body_excl = {str(b).lower() for b in body_cfg.get("exclude", [])}
    body = veh.get("body")
    if body and str(body).lower() in body_excl:
        reasons.append(f"body_excluded:{body}")

    req_drive = site_cfg.get("drive")
    drive = veh.get("drive")
    if req_drive and drive and str(drive).lower() not in ("unknown", str(req_drive).lower()):
        reasons.append(f"drive_excluded:{drive}")

    eng_cfg = search_cfg.get("engine") or {}
    eng_excl = {str(e).lower() for e in eng_cfg.get("exclude", [])}
    eng_inc = {str(e).lower() for e in eng_cfg.get("include", [])}
    eng = veh.get("engine")
    if eng and str(eng).lower() != "unknown":
        if str(eng).lower() in eng_excl:
            reasons.append(f"engine_excluded:{eng}")
        elif eng_inc and str(eng).lower() not in eng_inc:
            reasons.append(f"engine_not_included:{eng}")

    trims_cfg = search_cfg.get("trims") or {}
    trims_excl = {str(t).lower() for t in trims_cfg.get("exclude", [])}
    trims_inc = {str(t).lower() for t in trims_cfg.get("include", [])}
    trim = veh.get("trim")
    if trim and str(trim).lower() != "unknown":
        if str(trim).lower() in trims_excl:
            reasons.append(f"trim_excluded:{trim}")
        elif trims_inc and str(trim).lower() not in trims_inc:
            reasons.append(f"trim_not_included:{trim}")

    # Damage exclusions
    excl_kws = list(
        dict.fromkeys(
            [str(k) for k in ((common_rules or {}).get("exclude_damage") or [])]
            + [str(k) for k in (search_cfg.get("exclude_damage") or [])]
        )
    )
    for field_name, val in (("primary", lst.get("damage") or ""), ("secondary", lst.get("secondary_damage") or "")):
        if not val:
            continue
        for kw in excl_kws:
            if re.search(rf"\b{re.escape(kw)}\b", str(val), re.I):
                reasons.append(f"damage_{field_name}:{kw.lower()}")
                break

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
    if cur in ("counteroffer", "refused") and dec == "bidding":
        # Only transition back to upcoming/live if a genuinely new future round has opened
        if has_new_future_round and inc in ("upcoming", "live"):
            return inc
        return cur
    if inc == "disappeared":
        # Preserve confirmed not_sold for all lots and pending_result for tracked (watching/bidding) lots;
        # new/rejected lots in pending_result transition to disappeared so ended unreviewed lots drop off BOARD "Новые".
        if cur == "not_sold":
            return cur
        if cur == "pending_result" and dec in ("watching", "bidding"):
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


def _strip_internal_keys(data: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in data.items() if not str(k).startswith("_")}


# ---------------------------------------------------------------------------
# Canonical card rendering (YAML SSOT frontmatter + clean Markdown view)
# ---------------------------------------------------------------------------

def _trim_display(veh: dict[str, Any]) -> str:
    trim = veh.get("trim") or "unknown"
    eng = veh.get("engine")
    if trim == "unknown":
        return f"unknown ({eng})" if eng else "unknown"
    if eng and str(eng).lower() not in str(trim).lower():
        return f"{trim} {eng}"
    return str(trim)


def _lot_effective_prices(lot: dict[str, Any]) -> dict[str, Any]:
    lst = lot.get("listing") or {}
    hist = lot.get("history") or {}
    cur_h = hist.get("current_resolved") or {}
    cb = cur_h.get("current_bid_usd") if cur_h.get("current_bid_usd") is not None else lst.get("current_bid_usd")
    res = cur_h.get("seller_reserve_usd") if cur_h.get("seller_reserve_usd") is not None else hist.get("seller_reserve_usd")
    bn = cur_h.get("buy_now_usd") if cur_h.get("buy_now_usd") is not None else lst.get("buy_now_usd")
    live = cur_h.get("live_at_gmt") or lst.get("auction_start_gmt")
    timed = cur_h.get("timed_at_gmt")
    sale_type = cur_h.get("sale_type") or hist.get("sale_type")
    return {
        "current_bid_usd": cb,
        "seller_reserve_usd": res,
        "buy_now_usd": bn,
        "live_at_gmt": live,
        "timed_at_gmt": timed,
        "sale_type": sale_type,
    }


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


def render_vehicle_card(
    vehicle_data: dict[str, Any],
    related_lots: list[dict[str, Any]],
    *,
    notes: str | None = None,
) -> str:
    clean = _strip_internal_keys(vehicle_data)
    clean["schema_version"] = 2
    clean["entity"] = "vehicle"
    clean["vin"] = str(clean["vin"]).upper()
    clean.setdefault("external_history_rounds", [])

    veh = clean.get("vehicle") or {}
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
        "schema_version": 2,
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
        "",
        "## Лоты",
        "",
        "<!-- auto:vehicle-lots:start -->",
    ]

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
            lines.append(
                f"| {rel_link} | {lot.get('platform') or '—'} | `{astate}` | `{dec}` | {mk} | "
                f"{_fmt_d_cell(lot.get('desire'))} | {_fmt_r_cell(lot.get('repair'))} | "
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


def render_lot_card(
    lot_data: dict[str, Any],
    vehicle_data: dict[str, Any] | None = None,
    *,
    sibling_lots: list[dict[str, Any]] | None = None,
    notes: str | None = None,
) -> str:
    clean = _strip_internal_keys(lot_data)
    lid = str(clean["lot_id"])
    vin = str(clean["vin"]).upper()
    line = str(clean["line"])
    veh = (vehicle_data or {}).get("vehicle") or {}
    lst = clean.get("listing") or {}

    ordered_fm = {
        "schema_version": 2,
        "entity": "lot",
        "lot_id": lid,
        "vin": vin,
        "line": line,
        "platform": clean.get("platform"),
        "url": clean.get("url"),
        "iaai_item_id": clean.get("iaai_item_id"),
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
            "thumb_url": lst.get("thumb_url"),
            "thumb_fallback_url": lst.get("thumb_fallback_url"),
        },
        "history": clean.get("history"),
        "desire": clean.get("desire"),
        "repair": clean.get("repair"),
        "value": clean.get("value"),
        "open_questions": list(clean.get("open_questions") or []),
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

    # Desire section (D)
    des = ordered_fm.get("desire")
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
            f"Расчёт: `{des.get('computed_at') or '—'}` | Итог `D`: {d_val}.",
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
            f"| Логистика США → Грузия | {fmt_usd(log.get('total_logistics_usd'))} | {log.get('export_port_label') or '—'} (inland {fmt_usd(log.get('inland_usd'))} + море {fmt_usd(log.get('ocean_suv_usd'))} + порт {fmt_usd(log.get('port_unloading_georgia_usd'))} + страх. {fmt_usd(log.get('insurance_usd'))}) |",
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
                if bm.get("v_limit") is not None:
                    bm_s += f" (v_limit: {fmt_usd(bm['v_limit'])})"
                eq_s = f"{fmt_signed_usd(sc.get('equity_usd'))} ({sc['discount_pct']}%)" if sc.get("equity_usd") is not None else "—"
                lines.append(
                    f"| `{sname}` | {fmt_usd(sc.get('repair_usd'))} + {fmt_usd(sc.get('buffer_usd'))} | {fmt_usd(sc.get('total_cost_at_ref_bid_usd'))} | {eq_s} | {bm_s} |"
                )

    # Open questions
    oq = list(ordered_fm["open_questions"])
    if isinstance(hist, dict):
        for c in (hist.get("unresolved_conflicts") or []):
            if c not in oq:
                oq.append(f"[HISTORY] {c}")
    if isinstance(rep, dict):
        for bi in (rep.get("blocking_issues") or []):
            if bi not in oq:
                oq.append(f"[REPAIR] {bi}")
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


def save_vehicle_card(
    repo_root: Path,
    vehicle_data: dict[str, Any],
    related_lots: list[dict[str, Any]],
) -> Path:
    path = vehicle_card_path(repo_root, str(vehicle_data["line"]), str(vehicle_data["vin"]))
    path.parent.mkdir(parents=True, exist_ok=True)
    notes = vehicle_data.get("_notes")
    if notes is None and path.exists():
        _, old_body = parse_card_text(path.read_text(encoding="utf-8"))
        notes = _extract_manual_notes(old_body)
    text = render_vehicle_card(vehicle_data, related_lots, notes=notes)
    path.write_text(text, encoding="utf-8", newline="\n")
    return path


def save_lot_card(
    repo_root: Path,
    lot_data: dict[str, Any],
    vehicle_data: dict[str, Any] | None = None,
    *,
    sibling_lots: list[dict[str, Any]] | None = None,
) -> Path:
    path = lot_card_path(repo_root, str(lot_data["line"]), str(lot_data["lot_id"]))
    path.parent.mkdir(parents=True, exist_ok=True)
    notes = lot_data.get("_notes")
    if notes is None and path.exists():
        _, old_body = parse_card_text(path.read_text(encoding="utf-8"))
        notes = _extract_manual_notes(old_body)
    text = render_lot_card(lot_data, vehicle_data, sibling_lots=sibling_lots, notes=notes)
    path.write_text(text, encoding="utf-8", newline="\n")
    return path


def sync_all_vehicle_backlinks(repo_root: Path) -> int:
    """Ensure every vehicle card's auto-generated ## Лоты table matches registry/lots/."""
    vehicles = load_all_vehicles(repo_root)
    lots = load_all_lots(repo_root)
    lots_by_vin: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for lot in lots.values():
        lots_by_vin[str(lot["vin"]).upper()].append(lot)

    updated = 0
    for vin, vdata in sorted(vehicles.items()):
        path = vehicle_card_path(repo_root, str(vdata["line"]), vin)
        new_text = render_vehicle_card(vdata, lots_by_vin.get(vin, []), notes=vdata.get("_notes"))
        old_text = path.read_text(encoding="utf-8") if path.exists() else ""
        if new_text != old_text:
            path.write_text(new_text, encoding="utf-8", newline="\n")
            updated += 1
    return updated


# ---------------------------------------------------------------------------
# BOARD.md generation
# ---------------------------------------------------------------------------

def _lot_signal_codes(
    lot: dict[str, Any],
    vehicle: dict[str, Any] | None,
    sibling_lots: list[dict[str, Any]],
    *,
    out_of_criteria_reasons: list[str] | None = None,
    search_suspended: bool = False,
) -> list[str]:
    """Return machine-readable signal codes for a lot (used by JSON export)."""
    codes: list[str] = []
    astate = str(lot.get("auction_state") or "upcoming")
    dec = str(lot.get("decision") or "new")
    lst = lot.get("listing") or {}
    veh = (vehicle or {}).get("vehicle") or {}

    if dec == "bidding" and astate == "counteroffer":
        codes.append("counteroffer")
    elif dec == "bidding" and astate in ("refused", "not_sold"):
        codes.append(f"bidding_{astate}")
    elif dec in ("bidding", "watching") and astate == "disappeared":
        codes.append("disappeared")

    if search_suspended and dec in ("bidding", "watching"):
        codes.append("search_suspended")
    if out_of_criteria_reasons and dec in ("bidding", "watching"):
        codes.append("out_of_criteria")
    if any(s.get("lot_id") != lot.get("lot_id") for s in sibling_lots):
        codes.append("relist")
    if lst.get("seller_status") == "likely_insurance":
        codes.append("likely_insurance")
    if lst.get("export_ok") is False:
        codes.append("no_export")
    if veh.get("year") == 2021 and not veh.get("manufacture_year"):
        codes.append("check_2020_mfg")
    if lst.get("keys") and "missing" in str(lst["keys"]).lower():
        codes.append("no_keys")
    if lst.get("airbags") and str(lst["airbags"]).lower() not in ("intact", "none", "not deployed"):
        codes.append("srs_check")
    return codes


def _git_head_sha(repo_root: Path) -> str | None:
    try:
        res = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            timeout=5,
        )
        if res.returncode == 0:
            sha = res.stdout.strip()
            return sha or None
    except Exception:
        pass
    return None


def build_board_json(
    repo_root: Path,
    *,
    generated_at: str | None = None,
    commit_sha: str | None = None,
    repo_slug: str = "AmberFoundry/auctioneer",
) -> dict[str, Any]:
    """Build unified SSOT JSON bundle for interactive web UI (GitHub Pages)."""
    searches = load_searches(repo_root)
    common_rules = load_yaml_file(repo_root / "rules" / "common.yaml") if (repo_root / "rules" / "common.yaml").exists() else {}
    vehicles = load_all_vehicles(repo_root)
    lots = load_all_lots(repo_root)

    lots_by_vin: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for lot in lots.values():
        lots_by_vin[str(lot["vin"]).upper()].append(lot)

    s_by_line = searches_by_line(searches)

    lot_match_info: dict[str, dict[str, Any]] = {}
    for lid, lot in lots.items():
        veh = vehicles.get(lot["vin"])
        line = str(lot.get("line") or "")
        line_searches = s_by_line.get(line) or []
        active_searches = [s for s in line_searches if s.get("status") == "active"]
        all_suspended = bool(line_searches) and all(s.get("status") in ("suspended", "retired") for s in line_searches)

        matched_active: list[str] = []
        fail_reasons: list[str] = []
        for scfg in active_searches:
            if veh is None:
                continue
            ok, reas = evaluate_lot_against_search(veh, lot, scfg, common_rules)
            if ok:
                matched_active.append(scfg["id"])
            else:
                fail_reasons.extend(reas)

        lot_match_info[lid] = {
            "matched_active": matched_active,
            "matches_any_active": bool(matched_active),
            "out_of_criteria_reasons": [] if matched_active else list(dict.fromkeys(fail_reasons)),
            "all_suspended": all_suspended,
        }

    bidding_cnt = 0
    watching_cnt = 0
    new_active_cnt = 0
    won_cnt = 0
    sold_cnt = 0
    rejected_cnt = 0
    new_disappeared_cnt = 0
    new_hidden_ooc_cnt = 0

    new_by_search_cnt: dict[str, int] = defaultdict(int)
    lot_entries: list[dict[str, Any]] = []

    for lid in sorted(lots.keys()):
        lot = lots[lid]
        vin = str(lot["vin"]).upper()
        veh = vehicles.get(vin)
        siblings = lots_by_vin.get(vin, [])
        dec = str(lot.get("decision") or "new")
        astate = str(lot.get("auction_state") or "upcoming")
        mi = lot_match_info[lid]

        if astate == "won":
            bucket = "won"
            won_cnt += 1
        elif astate == "sold":
            bucket = "sold"
            sold_cnt += 1
        elif dec == "rejected":
            bucket = "rejected"
            rejected_cnt += 1
        elif dec == "bidding":
            bucket = "bidding"
            bidding_cnt += 1
        elif dec == "watching":
            bucket = "watching"
            watching_cnt += 1
        elif astate == "disappeared":
            bucket = "hidden_disappeared"
            new_disappeared_cnt += 1
        elif mi["matches_any_active"]:
            bucket = "new"
            new_active_cnt += 1
            for sid in mi["matched_active"]:
                new_by_search_cnt[sid] += 1
        else:
            bucket = "hidden_out_of_criteria"
            new_hidden_ooc_cnt += 1

        clean_lot = _strip_internal_keys(lot)
        eff = _lot_effective_prices(lot)
        sigs = _lot_signal_codes(
            lot,
            veh,
            siblings,
            out_of_criteria_reasons=mi["out_of_criteria_reasons"],
            search_suspended=mi["all_suspended"],
        )
        sibling_ids = sorted(str(s["lot_id"]) for s in siblings if s.get("lot_id") != lid)

        lot_entries.append({
            "lot_id": lid,
            "vin": vin,
            "line": clean_lot.get("line"),
            "platform": clean_lot.get("platform"),
            "url": clean_lot.get("url"),
            "iaai_item_id": clean_lot.get("iaai_item_id"),
            "card_path": lot.get("_path"),
            "first_seen_at": clean_lot.get("first_seen_at"),
            "last_seen_at": clean_lot.get("last_seen_at"),
            "first_snapshot": clean_lot.get("first_snapshot"),
            "auction_state": astate,
            "decision": dec,
            "decision_reason": clean_lot.get("decision_reason"),
            "decision_at": clean_lot.get("decision_at"),
            "v_limit_usd": clean_lot.get("v_limit_usd"),
            "counteroffer_usd": clean_lot.get("counteroffer_usd"),
            "board_bucket": bucket,
            "matched_active_searches": mi["matched_active"],
            "matches_active_search": mi["matches_any_active"],
            "out_of_criteria_reasons": mi["out_of_criteria_reasons"],
            "search_suspended": mi["all_suspended"],
            "sibling_lot_ids": sibling_ids,
            "effective": {
                "current_bid_usd": eff.get("current_bid_usd"),
                "seller_reserve_usd": eff.get("seller_reserve_usd"),
                "buy_now_usd": eff.get("buy_now_usd"),
                "sale_type": eff.get("sale_type"),
                "live_at_gmt": eff.get("live_at_gmt"),
                "timed_at_gmt": eff.get("timed_at_gmt"),
            },
            "signals": sigs,
            "listing": clean_lot.get("listing") or {},
            "history": clean_lot.get("history"),
            "desire": clean_lot.get("desire"),
            "repair": clean_lot.get("repair"),
            "value": clean_lot.get("value"),
            "open_questions": list(clean_lot.get("open_questions") or []),
            "notes": lot.get("_notes"),
        })

    search_entries: list[dict[str, Any]] = []
    for sid in sorted(searches.keys()):
        scfg = searches[sid]
        line = str(scfg.get("line") or sid)
        line_lots = [l for l in lots.values() if l.get("line") == line]
        b_c = sum(1 for l in line_lots if l.get("decision") == "bidding" and l.get("auction_state") not in FINAL_AUCTION_STATES)
        w_c = sum(1 for l in line_lots if l.get("decision") == "watching" and l.get("auction_state") not in FINAL_AUCTION_STATES)
        site_cfg = scfg.get("site") or {}
        search_entries.append({
            "id": sid,
            "line": line,
            "status": scfg.get("status") or "active",
            "suspended_at": scfg.get("suspended_at"),
            "suspended_reason": scfg.get("suspended_reason"),
            "retired_at": scfg.get("retired_at"),
            "retired_reason": scfg.get("retired_reason"),
            "site": {
                "url": site_cfg.get("url"),
                "make": site_cfg.get("make"),
                "model": site_cfg.get("model"),
                "year": site_cfg.get("year"),
                "odometer_mi": site_cfg.get("odometer_mi"),
            },
            "counts": {
                "bidding": b_c,
                "watching": w_c,
                "new_active": new_by_search_cnt.get(sid, 0),
                "total_lots": len(line_lots),
            },
        })

    vehicle_entries: dict[str, dict[str, Any]] = {}
    for vin in sorted(vehicles.keys()):
        vobj = vehicles[vin]
        v = vobj.get("vehicle") or {}
        v_lids = sorted(str(l["lot_id"]) for l in lots_by_vin.get(vin, []))
        vehicle_entries[vin] = {
            "vin": vin,
            "line": vobj.get("line"),
            "make": v.get("make"),
            "model": v.get("model"),
            "year": v.get("year"),
            "manufacture_year": v.get("manufacture_year"),
            "manufacture_date_raw": v.get("manufacture_date_raw"),
            "trim": v.get("trim"),
            "engine": v.get("engine"),
            "trim_display": _trim_display(v),
            "body": v.get("body"),
            "drive": v.get("drive"),
            "confirmed_packages": list(v.get("confirmed_packages") or []),
            "window_sticker_source": v.get("window_sticker_source"),
            "first_seen_at": v.get("first_seen_at"),
            "external_history_rounds": list(vobj.get("external_history_rounds") or []),
            "lot_ids": v_lids,
            "notes": vobj.get("_notes"),
            "card_path": vobj.get("_path"),
        }

    return {
        "schema_version": 1,
        "generated_at": generated_at or utc_now_iso(),
        "commit_sha": commit_sha if commit_sha is not None else _git_head_sha(repo_root),
        "repo": repo_slug,
        "workflow": {
            "apply_decision": "apply_decision.yml",
            "branch": "main",
            "input_name": "decisions_json",
        },
        "rules": {
            "decisions": list(DECISIONS),
            "public_auction_states": list(PUBLIC_AUCTION_STATES),
            "participant_auction_states": list(PARTICIPANT_AUCTION_STATES),
            "final_auction_states": list(FINAL_AUCTION_STATES),
            "allowed_decision_transitions": {k: sorted(v) for k, v in ALLOWED_DECISION_TRANSITIONS.items()},
        },
        "summary": {
            "vehicles_count": len(vehicles),
            "lots_count": len(lots),
            "bidding_count": bidding_cnt,
            "watching_count": watching_cnt,
            "new_active_count": new_active_cnt,
            "won_count": won_cnt,
            "rejected_count": rejected_cnt,
            "sold_count": sold_cnt,
            "new_disappeared_count": new_disappeared_cnt,
            "new_hidden_out_of_criteria_count": new_hidden_ooc_cnt,
        },
        "searches": search_entries,
        "vehicles": vehicle_entries,
        "lots": lot_entries,
    }


def cmd_export_json(args: argparse.Namespace) -> int:
    repo_root = Path(args.repo_root).resolve()
    payload = build_board_json(
        repo_root,
        commit_sha=args.commit_sha,
        repo_slug=args.repo,
    )
    indent = None if args.compact else 2
    text = json.dumps(payload, ensure_ascii=False, indent=indent) + "\n"
    if args.out:
        out_path = Path(args.out)
        if not out_path.is_absolute():
            out_path = repo_root / out_path
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(text, encoding="utf-8", newline="\n")
        print(json.dumps({
            "status": "ok",
            "out": str(out_path),
            "lots_count": payload["summary"]["lots_count"],
            "vehicles_count": payload["summary"]["vehicles_count"],
            "generated_at": payload["generated_at"],
        }, ensure_ascii=False))
    else:
        print(text, end="")
    return EXIT_OK


_BATCH_ALLOWED_KEYS = {
    "lot_id",
    "decision",
    "auction_state",
    "reason",
    "v_limit",
    "v_limit_usd",
    "counteroffer",
    "counteroffer_usd",
    "force",
}
_BATCH_MAX_ITEMS = 100


def apply_decision_batch(
    repo_root: Path,
    raw_payload: Any,
    *,
    now: str | None = None,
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

        old_dec = str(lot_copy.get("decision") or "new")
        old_state = str(lot_copy.get("auction_state") or "upcoming")

        dec_given = "decision" in item and item["decision"] is not None
        state_given = "auction_state" in item and item["auction_state"] is not None
        new_dec = str(item["decision"]).strip() if dec_given else old_dec
        new_state = str(item["auction_state"]).strip() if state_given else old_state
        force = bool(item.get("force", False))

        if new_dec not in DECISIONS:
            return False, [], f"Item #{idx} ({lid}): invalid decision `{new_dec}`"
        if new_state not in AUCTION_STATES:
            return False, [], f"Item #{idx} ({lid}): invalid auction_state `{new_state}`"

        if dec_given and not force:
            allowed = ALLOWED_DECISION_TRANSITIONS.get(old_dec, set())
            if new_dec not in allowed:
                return False, [], f"Item #{idx} ({lid}): transition {old_dec} -> {new_dec} not allowed (set force=true to override)"

        if new_state in PARTICIPANT_AUCTION_STATES and new_dec != "bidding":
            return (
                False,
                [],
                f"Item #{idx} ({lid}): participant auction_state `{new_state}` requires decision=`bidding` (got `{new_dec}`)",
            )

        lot_copy["decision"] = new_dec
        lot_copy["auction_state"] = new_state

        if dec_given or "reason" in item:
            lot_copy["decision_at"] = ts
        if "reason" in item:
            rval = item["reason"]
            if rval is None or str(rval).strip() == "":
                lot_copy["decision_reason"] = None
            else:
                lot_copy["decision_reason"] = str(rval).strip()

        v_key = "v_limit_usd" if "v_limit_usd" in item else ("v_limit" if "v_limit" in item else None)
        if v_key is not None:
            vval = item[v_key]
            if vval is None or vval == "":
                lot_copy["v_limit_usd"] = None
            else:
                try:
                    vf = float(vval)
                except (TypeError, ValueError):
                    return False, [], f"Item #{idx} ({lid}): invalid {v_key} `{vval}`"
                if vf < 0:
                    return False, [], f"Item #{idx} ({lid}): {v_key} must be >= 0"
                lot_copy["v_limit_usd"] = int(round(vf)) if vf > 0 else None

        c_key = "counteroffer_usd" if "counteroffer_usd" in item else ("counteroffer" if "counteroffer" in item else None)
        if c_key is not None:
            cval = item[c_key]
            if cval is None or cval == "":
                new_co = None
            else:
                try:
                    cf = float(cval)
                except (TypeError, ValueError):
                    return False, [], f"Item #{idx} ({lid}): invalid {c_key} `{cval}`"
                if cf < 0:
                    return False, [], f"Item #{idx} ({lid}): {c_key} must be >= 0"
                new_co = int(round(cf)) if cf > 0 else None
        elif state_given and new_state != "counteroffer":
            new_co = None
        else:
            new_co = lot_copy.get("counteroffer_usd")

        if new_co is not None and (new_dec != "bidding" or new_state != "counteroffer"):
            return (
                False,
                [],
                f"Item #{idx} ({lid}): counteroffer_usd requires decision=`bidding` and auction_state=`counteroffer` (got decision=`{new_dec}`, auction_state=`{new_state}`)",
            )
        lot_copy["counteroffer_usd"] = new_co

        planned_changes.append({
            "lot_id": lid,
            "vin": str(lot_copy["vin"]).upper(),
            "decision": f"{old_dec} -> {new_dec}",
            "auction_state": f"{old_state} -> {new_state}",
            "reason": lot_copy.get("decision_reason"),
            "v_limit_usd": lot_copy.get("v_limit_usd"),
            "counteroffer_usd": lot_copy.get("counteroffer_usd"),
        })

    # Phase 2: All items valid — persist to SSOT cards and rebuild BOARD.md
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
        save_lot_card(
            repo_root,
            updated_lot,
            vehicles.get(vin),
            sibling_lots=lots_by_vin.get(vin, []),
        )

    for vin in sorted(affected_vins):
        if vin in vehicles:
            save_vehicle_card(repo_root, vehicles[vin], lots_by_vin.get(vin, []))

    write_board(repo_root, sync_vehicles=False)
    return True, planned_changes, None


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

    ok, changed, err = apply_decision_batch(repo_root, parsed)
    if not ok:
        print(f"[error] {err}", file=sys.stderr)
        return EXIT_ERROR

    if args.commit:
        subprocess.run(["git", "add", "registry/", "BOARD.md"], cwd=str(repo_root), check=True, capture_output=True)
        diff = subprocess.run(["git", "diff", "--cached", "--quiet"], cwd=str(repo_root))
        if diff.returncode != 0:
            lot_summary = ", ".join(dict.fromkeys(c["lot_id"] for c in changed[:5]))
            if len(changed) > 5:
                lot_summary += f" (+{len(changed) - 5})"
            msg = f"Decision update: {len(changed)} lot(s) [{lot_summary}]"
            subprocess.run(["git", "commit", "-m", msg], cwd=str(repo_root), check=True, capture_output=True)
            if args.push:
                subprocess.run(["git", "push", "origin", "main"], cwd=str(repo_root), check=True, capture_output=True)

    print(json.dumps({"status": "ok", "updated_count": len(changed), "updated": changed}, ensure_ascii=False, indent=2))
    return EXIT_OK


def _lot_flags_summary(
    lot: dict[str, Any],
    vehicle: dict[str, Any] | None,
    sibling_lots: list[dict[str, Any]],
    *,
    out_of_criteria_reasons: list[str] | None = None,
    search_suspended: bool = False,
) -> str:
    flags: list[str] = []
    astate = str(lot.get("auction_state") or "upcoming")
    dec = str(lot.get("decision") or "new")
    lst = lot.get("listing") or {}
    veh = (vehicle or {}).get("vehicle") or {}

    if dec == "bidding" and astate == "counteroffer":
        co = fmt_usd(lot.get("counteroffer_usd"))
        flags.append(f"🔥 **COUNTEROFFER {co}**")
    elif dec == "bidding" and astate in ("refused", "not_sold"):
        flags.append(f"⚠ `{astate}` → решить: `watching`/`rejected`")
    elif dec in ("bidding", "watching") and astate == "disappeared":
        flags.append("⚠ исчез — проверить `HISTORY`")

    if search_suspended and dec in ("bidding", "watching"):
        flags.append("⚠ поиск `suspended`")
    if out_of_criteria_reasons and dec in ("bidding", "watching"):
        flags.append(f"⚠ вне критериев ({', '.join(out_of_criteria_reasons[:2])})")

    others = [s for s in sibling_lots if s.get("lot_id") != lot.get("lot_id")]
    if others:
        prev_desc = ", ".join(
            f"{s['lot_id']}:{s.get('decision')}" + (f"({s['decision_reason']})" if s.get("decision_reason") else "")
            for s in others[:2]
        )
        flags.append(f"relist ({prev_desc})")

    if lst.get("seller_status") == "likely_insurance":
        flags.append("likely_ins")
    if lst.get("export_ok") is False:
        flags.append("no_export")
    if veh.get("year") == 2021 and not veh.get("manufacture_year"):
        flags.append("check_2020_mfg")
    if lst.get("keys") and "missing" in str(lst["keys"]).lower():
        flags.append("no_keys")
    if lst.get("airbags") and str(lst["airbags"]).lower() not in ("intact", "none", "not deployed"):
        flags.append(f"srs:{lst['airbags']}")
    return "; ".join(flags) if flags else "—"


def _d_sort_key(lot: dict[str, Any]) -> tuple[int, float, str]:
    des = lot.get("desire") or {}
    if not des:
        return (2, 0.0, str(lot.get("lot_id") or ""))
    if des.get("provisional"):
        return (1, -float(des.get("d_max") or 0.0), str(lot.get("lot_id") or ""))
    return (0, -float(des.get("d_raw") if des.get("d_raw") is not None else (des.get("d_display") or 0.0)), str(lot.get("lot_id") or ""))


def _live_sort_key(lot: dict[str, Any]) -> tuple[str, int, float, str]:
    prices = _lot_effective_prices(lot)
    live = str(prices.get("live_at_gmt") or "9999-99-99")
    dk = _d_sort_key(lot)
    return (live, dk[0], dk[1], str(lot.get("lot_id") or ""))


def render_board(repo_root: Path, *, generated_at: str | None = None) -> str:
    searches = load_searches(repo_root)
    common_rules = load_yaml_file(repo_root / "rules" / "common.yaml") if (repo_root / "rules" / "common.yaml").exists() else {}
    vehicles = load_all_vehicles(repo_root)
    lots = load_all_lots(repo_root)

    lots_by_vin: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for lot in lots.values():
        lots_by_vin[str(lot["vin"]).upper()].append(lot)

    s_by_line = searches_by_line(searches)

    # Evaluate dynamic search matching for every lot
    lot_match_info: dict[str, dict[str, Any]] = {}
    for lid, lot in lots.items():
        veh = vehicles.get(lot["vin"])
        line = str(lot.get("line") or "")
        line_searches = s_by_line.get(line) or []
        active_searches = [s for s in line_searches if s.get("status") == "active"]
        all_suspended = bool(line_searches) and all(s.get("status") in ("suspended", "retired") for s in line_searches)

        matched_active: list[str] = []
        fail_reasons: list[str] = []
        for scfg in active_searches:
            if veh is None:
                continue
            ok, reas = evaluate_lot_against_search(veh, lot, scfg, common_rules)
            if ok:
                matched_active.append(scfg["id"])
            else:
                fail_reasons.extend(reas)

        lot_match_info[lid] = {
            "matched_active": matched_active,
            "matches_any_active": bool(matched_active),
            "out_of_criteria_reasons": [] if matched_active else list(dict.fromkeys(fail_reasons)),
            "all_suspended": all_suspended,
        }

    # Partition lots for board sections
    bidding_active: list[dict[str, Any]] = []
    watching_active: list[dict[str, Any]] = []
    new_by_search: dict[str, list[dict[str, Any]]] = defaultdict(list)
    new_disappeared_cnt = 0
    new_out_of_criteria_cnt = 0
    won_lots: list[dict[str, Any]] = []
    sold_tracked: list[dict[str, Any]] = []
    sold_total = 0
    rejected_total = 0

    for lid, lot in lots.items():
        dec = str(lot.get("decision") or "new")
        astate = str(lot.get("auction_state") or "upcoming")
        mi = lot_match_info[lid]

        if astate == "won":
            won_lots.append(lot)
            continue
        if astate == "sold":
            sold_total += 1
            if dec in ("bidding", "watching"):
                sold_tracked.append(lot)
            continue
        if dec == "rejected":
            rejected_total += 1
            continue
        if dec == "bidding":
            bidding_active.append(lot)
            continue
        if dec == "watching":
            watching_active.append(lot)
            continue
        # dec == "new" and not sold/won
        if astate == "disappeared":
            new_disappeared_cnt += 1
            continue
        if mi["matches_any_active"]:
            for sid in mi["matched_active"]:
                new_by_search[sid].append(lot)
        else:
            new_out_of_criteria_cnt += 1

    ts = generated_at or utc_now_iso()
    lines = [
        "# BOARD — Сводная доска `auctioneer`",
        "",
        f"> Автогенерируемая проекция из `searches/*.yaml`, `registry/vehicles/` и `registry/lots/` (SSOT). Обновлено: `{ts}`.",
        f"> Всего автомобилей (VIN): **{len(vehicles)}** | Лотов: **{len(lots)}** | В торгах (`bidding`): **{len(bidding_active)}** | В наблюдении (`watching`): **{len(watching_active)}** | Выиграно (`won`): **{len(won_lots)}** | Отклонено (`rejected`): **{rejected_total}** | Продано (`sold`): **{sold_total}**.",
        "",
        "---",
        "",
        "## 1. Поиски (гипотезы)",
        "",
        "| Поиск | Статус | Линейка | `bidding` | `watching` | Новых (`new`) | Примечание |",
        "|---|---|---|---:|---:|---:|---|",
    ]

    for sid, scfg in sorted(searches.items()):
        line = str(scfg.get("line") or sid)
        st = str(scfg.get("status") or "active")
        b_cnt = sum(1 for x in bidding_active if x.get("line") == line)
        w_cnt = sum(1 for x in watching_active if x.get("line") == line)
        n_cnt = len(new_by_search.get(sid, []))
        note = scfg.get("suspended_reason") or scfg.get("retired_reason") or "—"
        lines.append(f"| [`{sid}`]({scfg['_path']}) | `{st}` | `{line}` | {b_cnt} | {w_cnt} | {n_cnt} | {note} |")

    def _render_focus_table(items: list[dict[str, Any]], *, show_limit: bool) -> list[str]:
        out_t: list[str] = []
        hdr = "| Лот | VIN | Авто | `mi` | `D` | `R` | `V` (Грузия) | Статус торгов | Ставка / Резерв / BN | "
        sep = "|---|---|---|---:|---:|---|---|---|---|"
        if show_limit:
            hdr += "Лимит | "
            sep += "---:|"
        hdr += "Торги (GMT) | Сигналы |"
        sep += "---|---|"
        out_t.extend([hdr, sep])
        for lot in items:
            lid = lot["lot_id"]
            vin = lot["vin"]
            line = lot["line"]
            veh_obj = vehicles.get(vin)
            veh = (veh_obj or {}).get("vehicle") or {}
            lst = lot.get("listing") or {}
            prices = _lot_effective_prices(lot)
            mi = lot_match_info[lid]
            lot_link = f"[`{lid}`](registry/lots/{line}/{lid}.md)"
            vin_link = f"[`{vin[-6:]}`](registry/vehicles/{line}/{vin}.md)"
            car_s = f"{veh.get('year') or '?'} {veh.get('model') or ''} {_trim_display(veh)}".strip()
            mk_s = f"{lst['mileage_k']}k" if lst.get("mileage_k") is not None else "—"
            fl = _lot_flags_summary(
                lot,
                veh_obj,
                lots_by_vin.get(vin, []),
                out_of_criteria_reasons=mi["out_of_criteria_reasons"],
                search_suspended=mi["all_suspended"],
            )
            row = (
                f"| {lot_link} | {vin_link} | {car_s} | {mk_s} | {_fmt_d_cell(lot.get('desire'))} | "
                f"{_fmt_r_cell(lot.get('repair'))} | {_fmt_v_cell(lot.get('value'))} | "
                f"`{lot.get('auction_state')}` | {_fmt_price_compact(prices)} | "
            )
            if show_limit:
                row += f"{fmt_usd(lot.get('v_limit_usd'))} | "
            row += f"`{prices.get('live_at_gmt') or 'TBD'}` | {fl} |"
            out_t.append(row)
        return out_t

    # Section 2: Bidding
    lines.extend(["", "## 2. В торгах (`decision: bidding`)", ""])
    if bidding_active:
        # Priority: counteroffer first, then refused/not_sold, then upcoming/live/pending by live date
        def _bidding_prio(x: dict[str, Any]) -> tuple[int, tuple[str, int, float, str]]:
            st = x.get("auction_state")
            rank = 0 if st == "counteroffer" else (1 if st in ("refused", "not_sold") else 2)
            return (rank, _live_sort_key(x))

        bidding_active.sort(key=_bidding_prio)
        lines.extend(_render_focus_table(bidding_active, show_limit=True))
    else:
        lines.append("_Активных лотов в торгах нет._")

    # Section 3: Watching
    lines.extend(["", "## 3. В наблюдении (`decision: watching`)", ""])
    if watching_active:
        watching_active.sort(key=_live_sort_key)
        lines.extend(_render_focus_table(watching_active, show_limit=False))
    else:
        lines.append("_Лотов в наблюдении нет._")

    # Section 4: New by active search
    lines.extend(["", "## 4. Новые (`decision: new`, активные поиски)", ""])
    any_new = False
    for sid, scfg in sorted(searches.items()):
        if scfg.get("status") != "active":
            continue
        group = new_by_search.get(sid, [])
        any_new = True
        group.sort(key=_d_sort_key)
        lines.extend([f"### `{sid}` ({len(group)} лотов)", ""])
        if not group:
            lines.append("_Новых подходящих лотов нет._")
            lines.append("")
            continue
        lines.extend([
            "| Лот | VIN | Авто | `mi` | `D` | Статус | Ставка / Резерв / BN | Торги (GMT) | Сигналы |",
            "|---|---|---|---:|---:|---|---|---|---|",
        ])
        for lot in group:
            lid = lot["lot_id"]
            vin = lot["vin"]
            line = lot["line"]
            veh_obj = vehicles.get(vin)
            veh = (veh_obj or {}).get("vehicle") or {}
            lst = lot.get("listing") or {}
            prices = _lot_effective_prices(lot)
            lot_link = f"[`{lid}`](registry/lots/{line}/{lid}.md)"
            vin_link = f"[`{vin[-6:]}`](registry/vehicles/{line}/{vin}.md)"
            car_s = f"{veh.get('year') or '?'} {_trim_display(veh)}".strip()
            mk_s = f"{lst['mileage_k']}k" if lst.get("mileage_k") is not None else "—"
            fl = _lot_flags_summary(lot, veh_obj, lots_by_vin.get(vin, []))
            lines.append(
                f"| {lot_link} | {vin_link} | {car_s} | {mk_s} | {_fmt_d_cell(lot.get('desire'))} | "
                f"`{lot.get('auction_state')}` | {_fmt_price_compact(prices)} | `{prices.get('live_at_gmt') or 'TBD'}` | {fl} |"
            )
        lines.append("")

    if not any_new:
        lines.append("_Активных поисков нет._")
        lines.append("")
    if new_disappeared_cnt or new_out_of_criteria_cnt:
        lines.append(
            f"_Скрыто из «Новых»: исчезли из выдачи до разбора — `{new_disappeared_cnt}`, "
            f"вне текущих критериев / приостановленных поисков — `{new_out_of_criteria_cnt}`._"
        )

    # Section 5: Won
    if won_lots:
        lines.extend(["", "## 5. Выигранные (`auction_state: won`)", ""])
        won_lots.sort(key=lambda x: str(x.get("decision_at") or x.get("last_seen_at") or ""), reverse=True)
        lines.extend(_render_focus_table(won_lots, show_limit=True))

    # Section 6: Completed (sold while bidding/watching) & archive stats
    lines.extend(["", "## 6. Завершённые и архив", ""])
    if sold_tracked:
        lines.extend([
            "**Проданы на аукционе (были в `bidding` / `watching`):**",
            "",
            "| Лот | VIN | Авто | Было решение | Исход | Финальная ставка / BN |",
            "|---|---|---|---|---|---|",
        ])
        for lot in sorted(sold_tracked, key=lambda x: str(x.get("last_seen_at") or ""), reverse=True):
            lid, vin, line = lot["lot_id"], lot["vin"], lot["line"]
            veh = (vehicles.get(vin) or {}).get("vehicle") or {}
            prices = _lot_effective_prices(lot)
            outcome = "не дотянули / ушёл другому" if lot.get("decision") == "bidding" else "ушёл другому"
            lines.append(
                f"| [`{lid}`](registry/lots/{line}/{lid}.md) | [`{vin[-6:]}`](registry/vehicles/{line}/{vin}.md) | "
                f"{veh.get('year') or '?'} {veh.get('model') or ''} {_trim_display(veh)} | `{lot.get('decision')}` | {outcome} | {_fmt_price_compact(prices)} |"
            )
        lines.append("")
    lines.append(
        f"Архив реестра: проданных (`sold`) — **{sold_total}**, отклонённых (`rejected`) — **{rejected_total}**."
    )

    return "\n".join(lines).rstrip() + "\n"


def write_board(repo_root: Path, *, generated_at: str | None = None, sync_vehicles: bool = True) -> Path:
    if sync_vehicles:
        sync_all_vehicle_backlinks(repo_root)
    text = render_board(repo_root, generated_at=generated_at)
    board_path = repo_root / "BOARD.md"
    board_path.write_text(text, encoding="utf-8", newline="\n")
    return board_path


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


def cmd_board(args: argparse.Namespace) -> int:
    repo_root = Path(args.repo_root).resolve()
    board_path = write_board(repo_root, sync_vehicles=not args.no_sync_vehicles)
    print(json.dumps({"status": "ok", "board": str(board_path.relative_to(repo_root))}, ensure_ascii=False))
    return EXIT_OK


def cmd_decide(args: argparse.Namespace) -> int:
    repo_root = Path(args.repo_root).resolve()
    vehicles = load_all_vehicles(repo_root)
    lots = load_all_lots(repo_root)
    lots_by_vin: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for lot in lots.values():
        lots_by_vin[lot["vin"]].append(lot)

    raw_ids = [t.strip() for t in re.split(r"[,\s]+", args.lot.strip()) if t.strip()]
    if not raw_ids:
        print("[error] No lot_ids provided", file=sys.stderr)
        return EXIT_ERROR

    now = utc_now_iso()
    changed: list[dict[str, Any]] = []
    affected_vins: set[str] = set()

    for lid in raw_ids:
        if lid not in lots:
            print(f"[error] Lot not found in registry/lots/: {lid}", file=sys.stderr)
            return EXIT_ERROR
        lot = lots[lid]
        old_dec = str(lot.get("decision") or "new")
        new_dec = args.decision if args.decision else old_dec
        old_state = str(lot.get("auction_state") or "upcoming")
        new_state = args.auction_state if args.auction_state else old_state

        if new_dec not in DECISIONS:
            print(f"[error] Invalid decision: {new_dec}", file=sys.stderr)
            return EXIT_ERROR
        if new_state not in AUCTION_STATES:
            print(f"[error] Invalid auction_state: {new_state}", file=sys.stderr)
            return EXIT_ERROR

        if args.decision and not args.force:
            allowed = ALLOWED_DECISION_TRANSITIONS.get(old_dec, set())
            if new_dec not in allowed:
                print(
                    f"[error] Lot {lid}: transition {old_dec} -> {new_dec} not allowed (use --force to override)",
                    file=sys.stderr,
                )
                return EXIT_ERROR

        if new_state in PARTICIPANT_AUCTION_STATES and new_dec != "bidding":
            print(
                f"[error] Lot {lid}: participant auction_state `{new_state}` requires decision=`bidding` (got `{new_dec}`)",
                file=sys.stderr,
            )
            return EXIT_ERROR

        if args.counteroffer is not None and args.counteroffer < 0:
            print(f"[error] Lot {lid}: --counteroffer must be >= 0", file=sys.stderr)
            return EXIT_ERROR
        new_co = (
            (int(round(args.counteroffer)) if args.counteroffer > 0 else None)
            if args.counteroffer is not None
            else (None if (args.auction_state and new_state != "counteroffer") else lot.get("counteroffer_usd"))
        )
        if new_co is not None and (new_dec != "bidding" or new_state != "counteroffer"):
            print(
                f"[error] Lot {lid}: counteroffer_usd requires decision=`bidding` and auction_state=`counteroffer` (got decision=`{new_dec}`, auction_state=`{new_state}`)",
                file=sys.stderr,
            )
            return EXIT_ERROR

        lot["decision"] = new_dec
        lot["auction_state"] = new_state
        if args.decision or args.reason is not None:
            lot["decision_at"] = now
        if args.reason is not None:
            lot["decision_reason"] = args.reason if args.reason != "" else None
        if args.v_limit is not None:
            lot["v_limit_usd"] = int(round(args.v_limit)) if args.v_limit > 0 else None
        lot["counteroffer_usd"] = new_co

        veh = vehicles.get(lot["vin"])
        save_lot_card(repo_root, lot, veh, sibling_lots=lots_by_vin.get(lot["vin"], []))
        affected_vins.add(lot["vin"])
        changed.append({
            "lot_id": lid,
            "vin": lot["vin"],
            "decision": f"{old_dec} -> {new_dec}",
            "auction_state": f"{old_state} -> {new_state}",
            "reason": lot.get("decision_reason"),
            "v_limit_usd": lot.get("v_limit_usd"),
            "counteroffer_usd": lot.get("counteroffer_usd"),
        })

    for vin in affected_vins:
        if vin in vehicles:
            save_vehicle_card(repo_root, vehicles[vin], lots_by_vin.get(vin, []))

    write_board(repo_root, sync_vehicles=False)

    if args.commit:
        subprocess.run(["git", "add", "registry/", "BOARD.md"], cwd=str(repo_root), check=True, capture_output=True)
        diff = subprocess.run(["git", "diff", "--cached", "--quiet"], cwd=str(repo_root))
        if diff.returncode != 0:
            msg = f"Decision update: {len(changed)} lot(s)"
            subprocess.run(["git", "commit", "-m", msg], cwd=str(repo_root), check=True, capture_output=True)
            if args.push:
                subprocess.run(["git", "push", "origin", "main"], cwd=str(repo_root), check=True, capture_output=True)

    print(json.dumps({"status": "ok", "updated": changed}, ensure_ascii=False, indent=2))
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
    for sid, scfg in sorted(searches.items()):
        st = scfg.get("status")
        if st not in SEARCH_STATUSES:
            errors.append(f"searches/{sid}.yaml: invalid status `{st}` (expected one of {SEARCH_STATUSES})")
        mpath = resolve_model_rules_path(repo_root, str(scfg.get("model_rules") or ""))
        if not mpath.exists():
            errors.append(f"searches/{sid}.yaml: missing model_rules `{scfg.get('model_rules')}`")

    vehicles: dict[str, dict[str, Any]] = {}
    v_root = repo_root / "registry" / "vehicles"
    if v_root.exists():
        for md in sorted(v_root.rglob("*.md")):
            try:
                data, _ = parse_card_text(md.read_text(encoding="utf-8"))
            except Exception as exc:
                errors.append(f"{md.relative_to(repo_root)}: parse error: {exc}")
                continue
            vin = str(data.get("vin") or "").upper()
            line = str(data.get("line") or "")
            if data.get("entity") != "vehicle":
                errors.append(f"{md.relative_to(repo_root)}: entity must be `vehicle`")
            if not VIN_RE.fullmatch(vin):
                errors.append(f"{md.relative_to(repo_root)}: invalid VIN `{vin}`")
            if md.stem.upper() != vin or md.parent.name != line:
                errors.append(f"{md.relative_to(repo_root)}: path does not match line=`{line}` / vin=`{vin}`")
            if vin in vehicles:
                errors.append(f"Duplicate vehicle VIN `{vin}`")
            vehicles[vin] = data

    lots: dict[str, dict[str, Any]] = {}
    l_root = repo_root / "registry" / "lots"
    if l_root.exists():
        for md in sorted(l_root.rglob("*.md")):
            try:
                data, _ = parse_card_text(md.read_text(encoding="utf-8"))
            except Exception as exc:
                errors.append(f"{md.relative_to(repo_root)}: parse error: {exc}")
                continue
            lid = str(data.get("lot_id") or "")
            vin = str(data.get("vin") or "").upper()
            line = str(data.get("line") or "")
            dec = str(data.get("decision") or "")
            astate = str(data.get("auction_state") or "")
            if data.get("entity") != "lot":
                errors.append(f"{md.relative_to(repo_root)}: entity must be `lot`")
            if not LOT_ID_RE.fullmatch(lid):
                errors.append(f"{md.relative_to(repo_root)}: invalid lot_id `{lid}`")
            if md.stem != lid or md.parent.name != line:
                errors.append(f"{md.relative_to(repo_root)}: path does not match line=`{line}` / lot_id=`{lid}`")
            if dec not in DECISIONS:
                errors.append(f"{md.relative_to(repo_root)}: invalid decision `{dec}`")
            if astate not in AUCTION_STATES:
                errors.append(f"{md.relative_to(repo_root)}: invalid auction_state `{astate}`")
            if astate in PARTICIPANT_AUCTION_STATES and dec != "bidding":
                errors.append(f"{md.relative_to(repo_root)}: participant auction_state `{astate}` requires decision=`bidding`")
            if data.get("counteroffer_usd") is not None and (dec != "bidding" or astate != "counteroffer"):
                errors.append(
                    f"{md.relative_to(repo_root)}: counteroffer_usd requires decision=`bidding` and auction_state=`counteroffer`"
                )
            if vin not in vehicles:
                errors.append(f"{md.relative_to(repo_root)}: orphan lot — missing vehicle card for VIN `{vin}`")
            elif str(vehicles[vin].get("line") or "") != line:
                errors.append(f"{md.relative_to(repo_root)}: lot line `{line}` != vehicle line `{vehicles[vin].get('line')}`")
            hist_blk = data.get("history")
            if isinstance(hist_blk, dict) and "sources" in hist_blk and hist_blk["sources"] is not None:
                h_srcs = hist_blk["sources"]
                if not isinstance(h_srcs, list):
                    errors.append(f"{md.relative_to(repo_root)}: history.sources must be a list")
                else:
                    seen_sids: set[str] = set()
                    for s_item in h_srcs:
                        if not isinstance(s_item, dict):
                            errors.append(f"{md.relative_to(repo_root)}: history.sources entry must be a mapping")
                            continue
                        sid = str(s_item.get("id") or "").strip()
                        sname = str(s_item.get("name") or "").strip()
                        surl = str(s_item.get("url") or "").strip()
                        if not sid or not sname or not (surl.startswith("http://") or surl.startswith("https://")):
                            errors.append(f"{md.relative_to(repo_root)}: invalid history.sources entry `{s_item}`")
                        elif sid in seen_sids:
                            errors.append(f"{md.relative_to(repo_root)}: duplicate history.sources id `{sid}`")
                        else:
                            seen_sids.add(sid)
            lst_blk = data.get("listing")
            if isinstance(lst_blk, dict):
                import thumbs as thumbs_mod  # noqa: WPS433

                for tfld in ("thumb_url", "thumb_fallback_url"):
                    terr = thumbs_mod.validate_thumb_ref(
                        lst_blk.get(tfld),
                        repo_root=repo_root,
                        check_local_exists=True,
                    )
                    if terr:
                        errors.append(f"{md.relative_to(repo_root)}: listing.{tfld}: {terr}")
            if lid in lots:
                errors.append(f"Duplicate lot_id `{lid}`")
            lots[lid] = data

    if not (repo_root / "BOARD.md").exists():
        warnings.append("BOARD.md has not been generated yet (run `tools/registry.py board`).")

    out = {
        "status": "ok" if not errors else "failed",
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
    p = argparse.ArgumentParser(description="Auctioneer SSOT Registry & BOARD.md CLI.")
    p.add_argument("--repo-root", default=str(REPO_ROOT_DEFAULT), help="Repository root path")
    sub = p.add_subparsers(dest="command", required=True)

    sp_ls = sub.add_parser("list-searches", help="List searches and their statuses")
    sp_ls.add_argument("--status", choices=list(SEARCH_STATUSES), default=None)
    sp_ls.set_defaults(func=cmd_list_searches)

    sp_b = sub.add_parser("board", help="Sync vehicle lot tables and regenerate BOARD.md")
    sp_b.add_argument("--no-sync-vehicles", action="store_true")
    sp_b.set_defaults(func=cmd_board)

    sp_ex = sub.add_parser("export-json", help="Export unified SSOT JSON bundle for GitHub Pages / web UI")
    sp_ex.add_argument("--out", default=None, help="Output file path (prints to stdout if omitted)")
    sp_ex.add_argument("--compact", action="store_true", help="Emit minified single-line JSON")
    sp_ex.add_argument("--commit-sha", default=None, help="Override commit SHA metadata")
    sp_ex.add_argument("--repo", default="AmberFoundry/auctioneer", help="Repository owner/name metadata")
    sp_ex.set_defaults(func=cmd_export_json)

    sp_d = sub.add_parser("decide", help="Update owner decision and/or participant auction_state on lot(s)")
    sp_d.add_argument("--lot", required=True, help="Comma/space-separated lot_id(s)")
    sp_d.add_argument("--decision", choices=list(DECISIONS), default=None)
    sp_d.add_argument("--auction-state", choices=list(AUCTION_STATES), default=None)
    sp_d.add_argument("--reason", default=None)
    sp_d.add_argument("--v-limit", type=float, default=None)
    sp_d.add_argument("--counteroffer", type=float, default=None)
    sp_d.add_argument("--force", action="store_true", help="Override transition guard")
    sp_d.add_argument("--commit", action="store_true", help="Commit changes to main")
    sp_d.add_argument("--push", action="store_true", help="Push main after commit")
    sp_d.set_defaults(func=cmd_decide)

    sp_ab = sub.add_parser("apply-batch", help="Atomically validate and apply JSON batch of owner decisions")
    sp_ab.add_argument("--file", default=None, help="Path to JSON file containing decision object or list")
    sp_ab.add_argument("--env-var", default=None, help="Environment variable name holding JSON payload")
    sp_ab.add_argument("--stdin", action="store_true", help="Read JSON payload from stdin")
    sp_ab.add_argument("--commit", action="store_true", help="Commit changes to main")
    sp_ab.add_argument("--push", action="store_true", help="Push main after commit")
    sp_ab.set_defaults(func=cmd_apply_batch)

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
