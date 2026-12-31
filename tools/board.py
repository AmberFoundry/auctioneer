#!/usr/bin/env python3
"""Read-only JSON Board projection CLI (`board` zone, see BOARD.md & docs/CONTRACT.md).

Consumes ONLY the public read-only API of `tools/registry.py` and `tools/mini_yaml.py`.
Never mutates `registry/`, `BOARD.md`, or git state.

Subcommands:
  board        Generate canonical JSON board projection (default: docs/data.json).
  export-json  Export unified SSOT JSON bundle for GitHub Pages / web UI (stdout if --out omitted).
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import defaultdict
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

BOARD_SCHEMA_VERSION = 1

BOARD_BUCKETS = (
    "bidding",
    "watching",
    "new",
    "won",
    "sold",
    "delisted",
    "rejected",
    "hidden_out_of_criteria",
)

# Explicit enum allowlists handled by BOARD bucket & UI logic.
# Any new value added in Core (`registry.py` / `schemas/lot.schema.json`) is a breaking change
# caught by `tests/test_board_contract.py`.
BOARD_HANDLED_DECISIONS = frozenset({"new", "watching", "bidding", "rejected"})
BOARD_HANDLED_AUCTION_STATES = frozenset({
    "upcoming",
    "live",
    "pending_result",
    "not_sold",
    "sold",
    "delisted",
    "counteroffer",
    "refused",
    "won",
})


def classify_board_bucket(
    decision: str,
    auction_state: str,
    *,
    matches_any_active: bool,
) -> str:
    """Map `(decision, auction_state, matches_any_active)` to canonical `board_bucket`."""
    if decision not in BOARD_HANDLED_DECISIONS:
        raise ValueError(f"Unhandled decision `{decision}` in BOARD projection")
    if auction_state not in BOARD_HANDLED_AUCTION_STATES:
        raise ValueError(f"Unhandled auction_state `{auction_state}` in BOARD projection")

    if auction_state == "won":
        return "won"
    if auction_state == "sold":
        return "sold"
    if auction_state == "delisted":
        return "delisted"
    if decision == "rejected":
        return "rejected"
    if decision == "bidding":
        return "bidding"
    if decision == "watching":
        return "watching"
    if matches_any_active:
        return "new"
    return "hidden_out_of_criteria"


def compute_lot_signals(
    lot: dict[str, Any],
    vehicle: dict[str, Any] | None,
    sibling_lots: list[dict[str, Any]],
    *,
    out_of_criteria_reasons: list[str] | None = None,
    search_suspended: bool = False,
    scoring_cfg: dict[str, Any] | None = None,
) -> list[str]:
    """Return machine-readable UI signal codes for a lot."""
    codes: list[str] = []
    astate = str(lot.get("auction_state") or "upcoming")
    dec = str(lot.get("decision") or "new")
    lst = lot.get("listing") or {}
    veh = (vehicle or {}).get("vehicle") or {}
    decl_yr, cliff = reg.customs_cliff_params(scoring_cfg)

    if dec == "bidding" and astate == "counteroffer":
        codes.append("counteroffer")
    elif dec == "bidding" and astate in ("refused", "not_sold"):
        codes.append(f"bidding_{astate}")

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

    mfg_yr = veh.get("manufacture_year")
    my_yr = veh.get("year")
    if mfg_yr is not None:
        if (decl_yr - int(mfg_yr)) > cliff:
            codes.append("excise_over_6y")
    elif my_yr is not None and (decl_yr - int(my_yr)) >= cliff:
        codes.append("check_2020_mfg")

    if lst.get("keys") and "missing" in str(lst["keys"]).lower():
        codes.append("no_keys")
    if lst.get("airbags") and str(lst["airbags"]).lower() not in ("intact", "none", "not deployed"):
        codes.append("srs_check")
    return codes


def build_board_json(
    repo_root: Path,
    *,
    generated_at: str | None = None,
    commit_sha: str | None = None,
    repo_slug: str = "AmberFoundry/auctioneer",
) -> dict[str, Any]:
    """Build unified read-only SSOT JSON bundle for interactive web UI (GitHub Pages)."""
    searches = reg.load_searches(repo_root)
    common_path = repo_root / "rules" / "common.yaml"
    common_rules = load_yaml_file(common_path) if common_path.exists() else {}
    scoring_cfg = reg.load_scoring_config(repo_root)
    vehicles = reg.load_all_vehicles(repo_root)
    lots = reg.load_all_lots(repo_root)

    lots_by_vin: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for lot in lots.values():
        lots_by_vin[str(lot["vin"]).upper()].append(lot)

    s_by_line = reg.searches_by_line(searches)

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
            ok, reas = reg.evaluate_lot_against_search(veh, lot, scfg, common_rules)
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

    bucket_counts: dict[str, int] = {b: 0 for b in BOARD_BUCKETS}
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

        bucket = classify_board_bucket(dec, astate, matches_any_active=mi["matches_any_active"])
        bucket_counts[bucket] += 1
        if bucket == "new":
            for sid in mi["matched_active"]:
                new_by_search_cnt[sid] += 1

        clean_lot = reg.strip_internal_keys(lot)
        eff = reg.lot_effective_prices(lot)
        sigs = compute_lot_signals(
            lot,
            veh,
            siblings,
            out_of_criteria_reasons=mi["out_of_criteria_reasons"],
            search_suspended=mi["all_suspended"],
            scoring_cfg=scoring_cfg,
        )
        sibling_ids = sorted(str(s["lot_id"]) for s in siblings if s.get("lot_id") != lid)
        desire_proj = reg.compute_lot_desire(veh, lot, scoring_cfg)
        w_by_dom = reg.collect_lot_warnings(lot, veh, scoring_cfg)
        flat_oqs = reg.flatten_open_questions(w_by_dom, include_history_and_repair=False)
        hist_obj = clean_lot.get("history") if isinstance(clean_lot.get("history"), dict) else None
        iaai_item_id = hist_obj.get("iaai_item_id") if hist_obj is not None else clean_lot.get("iaai_item_id")

        lot_entries.append({
            "lot_id": lid,
            "vin": vin,
            "line": clean_lot.get("line"),
            "platform": clean_lot.get("platform"),
            "url": clean_lot.get("url"),
            "iaai_item_id": iaai_item_id,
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
            "media": reg.normalize_media_for_yaml(clean_lot.get("media")),
            "history": clean_lot.get("history"),
            "desire": desire_proj,
            "repair": clean_lot.get("repair"),
            "value": clean_lot.get("value"),
            "warnings_by_domain": w_by_dom,
            "open_questions": flat_oqs,
            "notes": lot.get("_notes"),
        })

    search_entries: list[dict[str, Any]] = []
    for sid in sorted(searches.keys()):
        scfg = searches[sid]
        line = str(scfg.get("line") or sid)
        line_lots = [l for l in lots.values() if l.get("line") == line]
        b_c = sum(1 for l in line_lots if l.get("decision") == "bidding" and l.get("auction_state") not in reg.FINAL_AUCTION_STATES)
        w_c = sum(1 for l in line_lots if l.get("decision") == "watching" and l.get("auction_state") not in reg.FINAL_AUCTION_STATES)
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
            "trim_display": reg.trim_display(v),
            "body": v.get("body"),
            "drive": v.get("drive"),
            "confirmed_packages": list(v.get("confirmed_packages") or []),
            "window_sticker_source": v.get("window_sticker_source"),
            "first_seen_at": v.get("first_seen_at"),
            "provenance": reg.normalize_provenance_for_yaml(vobj.get("provenance")),
            "external_history_rounds": list(vobj.get("external_history_rounds") or []),
            "lot_ids": v_lids,
            "notes": vobj.get("_notes"),
            "card_path": vobj.get("_path"),
        }

    return {
        "schema_version": BOARD_SCHEMA_VERSION,
        "generated_at": generated_at or reg.utc_now_iso(),
        "commit_sha": commit_sha if commit_sha is not None else reg.read_git_head_sha(repo_root),
        "repo": repo_slug,
        "workflow": {
            "apply_decision": "apply_decision.yml",
            "branch": "main",
            "input_name": "decisions_json",
        },
        "rules": {
            "decisions": list(reg.DECISIONS),
            "public_auction_states": list(reg.PUBLIC_AUCTION_STATES),
            "participant_auction_states": list(reg.PARTICIPANT_AUCTION_STATES),
            "final_auction_states": list(reg.FINAL_AUCTION_STATES),
            "allowed_decision_transitions": {k: sorted(v) for k, v in reg.ALLOWED_DECISION_TRANSITIONS.items()},
        },
        "summary": {
            "vehicles_count": len(vehicles),
            "lots_count": len(lots),
            "bidding_count": bucket_counts["bidding"],
            "watching_count": bucket_counts["watching"],
            "new_active_count": bucket_counts["new"],
            "won_count": bucket_counts["won"],
            "rejected_count": bucket_counts["rejected"],
            "sold_count": bucket_counts["sold"],
            "delisted_count": bucket_counts["delisted"],
            "new_hidden_out_of_criteria_count": bucket_counts["hidden_out_of_criteria"],
        },
        "searches": search_entries,
        "vehicles": vehicle_entries,
        "lots": lot_entries,
    }


def cmd_board(args: argparse.Namespace) -> int:
    repo_root = Path(args.repo_root).resolve()
    payload = build_board_json(
        repo_root,
        commit_sha=args.commit_sha,
        repo_slug=args.repo,
    )
    indent = None if args.compact else 2
    text = json.dumps(payload, ensure_ascii=False, indent=indent) + "\n"
    out_path = Path(args.out)
    if not out_path.is_absolute():
        out_path = repo_root / out_path
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(text, encoding="utf-8", newline="\n")
    out_display = out_path.relative_to(repo_root).as_posix() if out_path.is_relative_to(repo_root) else str(out_path)
    print(json.dumps({
        "status": "ok",
        "out": out_display,
        "summary": payload["summary"],
        "generated_at": payload["generated_at"],
    }, ensure_ascii=False))
    return EXIT_OK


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


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Auctioneer read-only JSON Board CLI (`board` zone).")
    p.add_argument("--repo-root", default=str(REPO_ROOT_DEFAULT), help="Repository root path")
    sub = p.add_subparsers(dest="command", required=True)

    sp_b = sub.add_parser("board", help="Generate canonical JSON board projection (default: docs/data.json)")
    sp_b.add_argument("--out", default="docs/data.json", help="Output JSON file path (default: docs/data.json)")
    sp_b.add_argument("--compact", action="store_true", help="Emit minified single-line JSON")
    sp_b.add_argument("--commit-sha", default=None, help="Override commit SHA metadata")
    sp_b.add_argument("--repo", default="AmberFoundry/auctioneer", help="Repository owner/name metadata")
    sp_b.set_defaults(func=cmd_board)

    sp_ex = sub.add_parser("export-json", help="Export unified SSOT JSON bundle for GitHub Pages / web UI")
    sp_ex.add_argument("--out", default=None, help="Output file path (prints to stdout if omitted)")
    sp_ex.add_argument("--compact", action="store_true", help="Emit minified single-line JSON")
    sp_ex.add_argument("--commit-sha", default=None, help="Override commit SHA metadata")
    sp_ex.add_argument("--repo", default="AmberFoundry/auctioneer", help="Repository owner/name metadata")
    sp_ex.set_defaults(func=cmd_export_json)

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
