#!/usr/bin/env python3
"""Idempotent one-shot SSOT migrator: schema_version 2 -> 3 for Auctioneer.

Migrates `registry/vehicles/<line>/<VIN>.md` and `registry/lots/<line>/<lot_id>.md`:
  - Vehicles: adds `provenance` reconstructed deterministically from `rules/<line>.yaml`,
    `state/vpic_cache.json`, `manufacture_date_raw`, and `window_sticker_source`.
  - Lots:
      * moves `listing.thumb_url` / `listing.thumb_fallback_url` -> `media`;
      * moves root `iaai_item_id` -> `history.iaai_item_id`;
      * removes stored `desire` (verified bit-for-bit against pure projection `reg.compute_lot_desire`);
      * replaces root `open_questions` with domain-owned `listing.open_questions` (dropping derived
        passport warnings & v1 boilerplate, preserving genuine manual notes in `## Заметки`);
      * renames `value.v_limit_usd` -> `value.target_all_in_usd` (if `value` is populated);
      * bumps `schema_version` to 3 and regenerates Markdown bodies + `BOARD.md`.

Re-running `--write` on an already-migrated v3 registry produces 0 file changes.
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
import domain_rules  # noqa: E402
import registry as reg  # noqa: E402
import vin_validator  # noqa: E402

EXIT_OK = 0
EXIT_ERROR = 1

_LISTING_OQ_MARKERS = (
    "Уверенность по пробегу",
    "Пробег указан как",
    "Статус одометра",
    "Вторичное повреждение не проверено",
    "Уточнить вторичное повреждение",
    "Состояние на аукционе:",
    "Машина не на ходу",
    "расшифрован неуверенно",
    "не расшифрован: `doc: unverified`",
    "parts_only",
    "Чистый титул (",
    "Страховая с чистым титулом",
    "Продавец «No information»",
    "Продавец: «No information»",
    "Продавец в выдаче не указан",
    "Продавец не подтверждён",
    "Множественные повреждения",
    "Конфликт VIN",
)

_DROP_DERIVED_OR_BOILERPLATE_MARKERS = (
    "Неизвестный/низкоуверенный код VIN",
    "Фактический год выпуска ",
    "Конфликт по ",
    "Тип продажи `On Minimum Bid`, но числовой `Seller Reserve` не раскрыт.",
    "Разрешить вопросы структуры кузова, SRS, агрегатов",
    "Установить актуальное состояние торгов и окончател",
    "Собрать рыночные аналоги в Грузии, сценарии ремонт",
)


def _classify_v2_open_questions(raw_oqs: list[Any]) -> tuple[list[str], list[str], list[str]]:
    """Partition v2 root `open_questions` into `(listing_oqs, dropped, preserved_notes)`."""
    listing_oqs: list[str] = []
    dropped: list[str] = []
    preserved_notes: list[str] = []

    for q in raw_oqs or []:
        qs = str(q or "").strip()
        if not qs:
            continue
        if any(m in qs for m in _DROP_DERIVED_OR_BOILERPLATE_MARKERS):
            dropped.append(qs)
        elif any(m in qs for m in _LISTING_OQ_MARKERS):
            if qs not in listing_oqs:
                listing_oqs.append(qs)
        else:
            if qs not in preserved_notes:
                preserved_notes.append(qs)
    return listing_oqs, dropped, preserved_notes


def _append_migrated_notes(existing_notes: str | None, extra_lines: list[str]) -> str | None:
    if not extra_lines:
        return existing_notes
    base = (existing_notes or "").strip()
    if not base:
        base = "## Заметки"
    existing_lines = set(base.splitlines())
    additions: list[str] = []
    for line in extra_lines:
        bullet = f"- {line}"
        if bullet not in existing_lines and line not in base:
            additions.append(bullet)
    if not additions:
        return base
    return base.rstrip() + "\n\n" + "\n".join(additions)


def _reconstruct_vehicle_provenance(
    vdata: dict[str, Any],
    *,
    model_rules: dict[str, Any] | None,
    vpic_entries: dict[str, Any],
    related_lots: list[dict[str, Any]],
) -> dict[str, dict[str, Any]]:
    veh = vdata.get("vehicle") or {}
    vin = str(vdata.get("vin") or "").upper()
    year = veh.get("year")
    first_seen = veh.get("first_seen_at")
    ws_source = veh.get("window_sticker_source")

    sorted_lots = sorted(related_lots, key=lambda x: (str(x.get("first_seen_at") or ""), str(x.get("lot_id") or "")))
    primary_lot_id = str(sorted_lots[0]["lot_id"]) if sorted_lots else None
    has_scoring_eval = any(l.get("repair") or l.get("value") for l in sorted_lots)

    decoded = domain_rules.decode_vin(vin, model_rules) if model_rules else {"valid": False, "unknown_vin": True, "confidence": "unknown"}
    vds_key = vin_validator.vds_cache_key(vin, int(year) if year is not None else None) if len(vin) == 17 else ""
    has_vpic = vds_key in vpic_entries

    prov: dict[str, dict[str, Any]] = {}

    # 1. trim
    trim = veh.get("trim")
    if ws_source:
        prov["trim"] = {
            "source": "window_sticker",
            "actor": "scoring",
            "lot_id": primary_lot_id,
            "verified_at": first_seen,
            "evidence": str(ws_source),
        }
    elif trim not in (None, "", "unknown"):
        if decoded.get("valid") and not decoded.get("unknown_vin") and decoded.get("trim") == trim:
            prov["trim"] = {
                "source": reg.decode_source_to_provenance("rules", decoded.get("confidence")),
                "actor": "monitor",
                "lot_id": primary_lot_id,
                "verified_at": first_seen,
                "evidence": None,
            }
        elif has_vpic and not (model_rules and _has_possible_trims(vin, model_rules)):
            prov["trim"] = {
                "source": "vpic",
                "actor": "monitor",
                "lot_id": primary_lot_id,
                "verified_at": first_seen,
                "evidence": None,
            }
        else:
            prov["trim"] = {
                "source": "door_sticker",
                "actor": "triage",
                "lot_id": primary_lot_id,
                "verified_at": first_seen,
                "evidence": f"Подтверждено триажем (мигрировано из v2: {trim})",
            }
    else:
        prov["trim"] = {
            "source": "vin_rules_low",
            "actor": "monitor",
            "lot_id": primary_lot_id,
            "verified_at": first_seen,
            "evidence": None,
        }

    # 2. manufacture_year
    mfg_yr = veh.get("manufacture_year")
    if mfg_yr is not None:
        mfg_raw = veh.get("manufacture_date_raw")
        ev = f"Шильдик двери B-pillar: {mfg_raw} (мигрировано из v2)" if mfg_raw else "Шильдик двери B-pillar (мигрировано из v2)"
        prov["manufacture_year"] = {
            "source": "door_sticker",
            "actor": "scoring" if has_scoring_eval else "triage",
            "lot_id": primary_lot_id,
            "verified_at": first_seen,
            "evidence": ev,
        }

    # 3. engine, body, drive
    base_dec_src = reg.decode_source_to_provenance("rules", decoded.get("confidence"))
    for fld in ("engine", "body", "drive"):
        val = veh.get(fld)
        if val in (None, "", "unknown"):
            continue
        if decoded.get("valid") and decoded.get(fld) == val:
            fld_src = base_dec_src if decoded.get("confidence") in ("high", "medium") else "vin_rules_low"
        elif has_vpic:
            fld_src = "vpic"
        else:
            fld_src = "vin_rules_high"
        prov[fld] = {
            "source": fld_src,
            "actor": "monitor",
            "lot_id": primary_lot_id,
            "verified_at": first_seen,
            "evidence": None,
        }

    # 4. confirmed_packages
    if veh.get("confirmed_packages"):
        prov["confirmed_packages"] = {
            "source": "window_sticker",
            "actor": "scoring",
            "lot_id": primary_lot_id,
            "verified_at": first_seen,
            "evidence": str(ws_source or "Window Sticker (мигрировано из v2)"),
        }

    return prov


def _has_possible_trims(vin: str, model_rules: dict[str, Any]) -> bool:
    positions = [int(p) for p in (model_rules.get("vin_positions") or [])]
    if not positions or len(vin) != 17:
        return False
    code = "".join(vin[p - 1] for p in positions)
    entry = (model_rules.get("vin_map") or {}).get(code)
    return isinstance(entry, dict) and bool(entry.get("possible_trims"))


def migrate_registry(repo_root: Path, *, write: bool = False) -> dict[str, Any]:
    searches = reg.load_searches(repo_root)
    scoring_cfg = reg.load_scoring_config(repo_root)
    model_rules_by_line: dict[str, dict[str, Any]] = {}
    for sid, scfg in searches.items():
        line = str(scfg.get("line") or sid)
        mpath = reg.resolve_model_rules_path(repo_root, str(scfg["model_rules"]))
        if mpath.exists():
            model_rules_by_line[line] = load_yaml_file(mpath)

    vpic_cache = vin_validator.load_vpic_cache(repo_root / "state" / "vpic_cache.json")
    vpic_entries = vpic_cache.get("entries") or {}

    vehicles = reg.load_all_vehicles(repo_root)
    lots = reg.load_all_lots(repo_root)
    lots_by_vin: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for lobj in lots.values():
        lots_by_vin[str(lobj["vin"]).upper()].append(lobj)

    vehicles_migrated = 0
    vehicles_already_v3 = 0
    lots_migrated = 0
    lots_already_v3 = 0
    desire_mismatches: list[dict[str, Any]] = []
    preserved_notes_by_lot: dict[str, list[str]] = {}
    dropped_oqs_count = 0
    listing_oqs_count = 0

    # 1. Migrate vehicles in memory
    for vin, vdata in sorted(vehicles.items()):
        if vdata.get("schema_version") == reg.SCHEMA_VERSION and isinstance(vdata.get("provenance"), dict):
            vehicles_already_v3 += 1
            continue
        line = str(vdata.get("line") or "")
        vdata["provenance"] = _reconstruct_vehicle_provenance(
            vdata,
            model_rules=model_rules_by_line.get(line),
            vpic_entries=vpic_entries,
            related_lots=lots_by_vin.get(vin, []),
        )
        vdata["schema_version"] = reg.SCHEMA_VERSION
        vehicles_migrated += 1

    # 2. Migrate lots in memory
    for lid, ldata in sorted(lots.items()):
        if ldata.get("schema_version") == reg.SCHEMA_VERSION and "open_questions" not in ldata and "desire" not in ldata:
            lots_already_v3 += 1
            continue

        vin = str(ldata["vin"]).upper()
        vdata = vehicles.get(vin)
        lst = ldata.setdefault("listing", {})

        # 2a. Move listing.thumb_* -> lot.media
        t_url = lst.pop("thumb_url", None)
        t_fb = lst.pop("thumb_fallback_url", None)
        if ldata.get("media") is None:
            if t_url or t_fb:
                if isinstance(t_url, str) and t_url.startswith("thumbs/"):
                    m_src = "local_webp"
                else:
                    m_src = "vinscan"
                ldata["media"] = {
                    "thumb_url": t_url,
                    "thumb_fallback_url": t_fb,
                    "source": m_src,
                    "resolved_at": ldata.get("last_seen_at") or ldata.get("first_seen_at"),
                }
            else:
                ldata["media"] = None

        # 2b. Move root iaai_item_id -> history.iaai_item_id
        root_iaai = ldata.pop("iaai_item_id", None)
        hist = ldata.get("history")
        if isinstance(hist, dict):
            if "iaai_item_id" not in hist or hist.get("iaai_item_id") is None:
                # Place iaai_item_id at front of history mapping for clean diff
                new_hist = {"iaai_item_id": str(root_iaai) if root_iaai is not None else None}
                for hk, hv in hist.items():
                    if hk != "iaai_item_id":
                        new_hist[hk] = hv
                ldata["history"] = new_hist
        elif root_iaai is not None:
            raise ValueError(f"Lot {lid} has iaai_item_id={root_iaai!r} without a history block")

        # 2c. Verify & remove stored desire (pure projection now!)
        old_des = ldata.pop("desire", None)
        proj_des = reg.compute_lot_desire(vdata, ldata, scoring_cfg)
        old_cmp = (old_des.get("d_display"), old_des.get("d_min"), old_des.get("d_max")) if isinstance(old_des, dict) else None
        new_cmp = (proj_des.get("d_display"), proj_des.get("d_min"), proj_des.get("d_max")) if isinstance(proj_des, dict) else None
        if old_cmp != new_cmp:
            desire_mismatches.append({"lot_id": lid, "vin": vin, "old": old_cmp, "projected": new_cmp})

        # 2d. Partition root open_questions -> listing.open_questions / dropped / ## Заметки
        old_oqs = ldata.pop("open_questions", None) or []
        l_oqs, dropped, p_notes = _classify_v2_open_questions(old_oqs)
        lst["open_questions"] = l_oqs
        listing_oqs_count += len(l_oqs)
        dropped_oqs_count += len(dropped)
        if p_notes:
            preserved_notes_by_lot[lid] = p_notes
            ldata["_notes"] = _append_migrated_notes(ldata.get("_notes"), p_notes)

        # 2e. Normalize value.v_limit_usd -> value.target_all_in_usd
        val = ldata.get("value")
        if isinstance(val, dict) and "v_limit_usd" in val:
            old_vl = val.pop("v_limit_usd")
            val.setdefault("target_all_in_usd", old_vl)
            b_max = val.get("b_max")
            if isinstance(b_max, dict):
                for s_bm in b_max.values():
                    if isinstance(s_bm, dict) and "v_limit" in s_bm:
                        s_bm["target_all_in"] = s_bm.pop("v_limit")

        ldata["schema_version"] = reg.SCHEMA_VERSION
        lots_migrated += 1

    files_written = 0
    if write:
        for vin, vdata in sorted(vehicles.items()):
            path = reg.vehicle_card_path(repo_root, str(vdata["line"]), vin)
            new_text = reg.render_vehicle_card(vdata, lots_by_vin.get(vin, []), notes=vdata.get("_notes"), scoring_cfg=scoring_cfg)
            old_text = path.read_text(encoding="utf-8") if path.exists() else ""
            if new_text != old_text:
                path.write_text(new_text, encoding="utf-8", newline="\n")
                files_written += 1

        for lid, ldata in sorted(lots.items()):
            vin = str(ldata["vin"]).upper()
            path = reg.lot_card_path(repo_root, str(ldata["line"]), lid)
            new_text = reg.render_lot_card(
                ldata,
                vehicles.get(vin),
                sibling_lots=lots_by_vin.get(vin, []),
                notes=ldata.get("_notes"),
                scoring_cfg=scoring_cfg,
            )
            old_text = path.read_text(encoding="utf-8") if path.exists() else ""
            if new_text != old_text:
                path.write_text(new_text, encoding="utf-8", newline="\n")
                files_written += 1

        if files_written > 0:
            reg.write_board(repo_root, sync_vehicles=False)

    return {
        "status": "ok",
        "written": bool(write),
        "files_written": files_written,
        "vehicles_migrated": vehicles_migrated,
        "vehicles_already_v3": vehicles_already_v3,
        "lots_migrated": lots_migrated,
        "lots_already_v3": lots_already_v3,
        "listing_oqs_kept": listing_oqs_count,
        "oqs_dropped_derived_or_boilerplate": dropped_oqs_count,
        "preserved_notes_lots_count": len(preserved_notes_by_lot),
        "preserved_notes_by_lot": preserved_notes_by_lot,
        "desire_mismatches_count": len(desire_mismatches),
        "desire_mismatches": desire_mismatches,
    }


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Idempotent Auctioneer SSOT migrator (schema_version 2 -> 3).")
    p.add_argument("--repo-root", default=str(REPO_ROOT_DEFAULT))
    p.add_argument("--write", action="store_true", help="Write migrated v3 cards and BOARD.md to disk")
    p.add_argument("--dry-run", action="store_true", help="Preview migration without writing files")
    args = p.parse_args(argv)

    repo_root = Path(args.repo_root).resolve()
    do_write = bool(args.write and not args.dry_run)
    report = migrate_registry(repo_root, write=do_write)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return EXIT_OK


if __name__ == "__main__":
    raise SystemExit(main())
