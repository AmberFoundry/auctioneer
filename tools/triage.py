#!/usr/bin/env python3
"""Passport triage CLI (`TRIAGE.md`) — post-MONITOR visual/sticker verification.

Resolves ambiguous VIN trims (e.g. VW Tiguan MY2021 pos4=2 -> SE / SE R-Line Black / SEL)
and critical manufacture years (MY2021 2020 vs 2021 Georgia 6-year excise cliff) by updating
ONLY objective facts in `registry/vehicles/<line>/<VIN>.md` without ever modifying owner
`decision` (`AGENTS.md`).

Non-matching `decision: new` lots (such as confirmed `SE` or `SEL` on `vw-tiguan-2021-2021`)
are automatically deactivated via `evaluate_lot_against_search()` into `hidden_out_of_criteria`
on `BOARD.md`, web UI (`data.json`), `HISTORY`, `SCORING`, and future `MONITOR` runs.

Subcommands:
  plan          List active lots requiring visual/sticker trim or manufacture_year verification.
  fetch-photos  Download high-res SSR photo galleries (VinScan.ge / Bid Rider) without a browser.
  apply         Validate and apply JSON/TSV triage observations to registry/vehicles/, recompute D,
                rebuild BOARD.md, and optionally commit/push to main.
"""

from __future__ import annotations

import argparse
import csv
import json
import re
import subprocess
import sys
import time
from collections import defaultdict
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT_DEFAULT = SCRIPT_DIR.parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from mini_yaml import load_yaml_file  # noqa: E402
import registry as reg  # noqa: E402
import thumbs  # noqa: E402

EXIT_OK = 0
EXIT_ERROR = 1

# Re-exported from registry core for backward compatibility
parse_manufacture_year = reg.parse_manufacture_year
normalize_confirmed_trim = reg.normalize_confirmed_trim

_DOOR_STICKER_EVIDENCE_RE = re.compile(
    r"(?:шильдик|табличк|sticker|label|b-pillar|tire|шин|\b2[135]5/[456][05]\s*r\d{2}\b)",
    re.I,
)


def _parse_list_arg(raw: str | None) -> set[str] | None:
    if not raw:
        return None
    tokens = [t.strip() for t in re.split(r"[,\s]+", raw.strip()) if t.strip()]
    return set(tokens) or None


def _allowed_trims_for_line(model_rules: dict[str, Any], search_cfg: dict[str, Any] | None) -> dict[str, str]:
    return reg.allowed_trims_for_line(model_rules, search_cfg)


def _infer_triage_trim_source(explicit_source: Any, evidence: str | None) -> str:
    if explicit_source is not None:
        s = str(explicit_source).strip().lower()
        if s in ("door_sticker", "triage_visual"):
            return s
        if s and s not in ("null", "none"):
            raise ValueError(f"Invalid triage source `{explicit_source}` (expected `door_sticker` or `triage_visual`)")
    if evidence and _DOOR_STICKER_EVIDENCE_RE.search(evidence):
        return "door_sticker"
    return "triage_visual"


def load_triage_observations(paths: list[Path]) -> tuple[str | None, list[dict[str, Any]]]:
    """Load triage observations from one or more JSON or compact TSV files."""
    observed_at: str | None = None
    rows: list[dict[str, Any]] = []

    for path in paths:
        text = path.read_text(encoding="utf-8")
        if path.suffix.lower() in (".tsv", ".txt"):
            clean_lines: list[str] = []
            for line in text.splitlines():
                s = line.strip()
                if not s:
                    continue
                if s.startswith("#"):
                    m = re.search(r"observed_at=(\S+)", s)
                    if m and not observed_at:
                        observed_at = m.group(1)
                    continue
                clean_lines.append(line)
            if not clean_lines:
                continue
            reader = csv.DictReader(clean_lines, delimiter="\t")
            for raw in reader:
                item: dict[str, Any] = {}
                for k, v in raw.items():
                    if k is None:
                        continue
                    ks = k.strip()
                    vs = v.strip() if isinstance(v, str) else v
                    item[ks] = vs if vs != "" else None
                rows.append(item)
        else:
            data = json.loads(text)
            if isinstance(data, list):
                rows.extend(data)
            elif isinstance(data, dict):
                if data.get("observed_at") and not observed_at:
                    observed_at = str(data["observed_at"])
                lots_list = data.get("lots")
                if not isinstance(lots_list, list):
                    raise ValueError(f"{path}: JSON object must contain a `lots` list")
                rows.extend(lots_list)
            else:
                raise ValueError(f"{path}: expected JSON object or array")
    return observed_at, rows


def _load_line_configs(repo_root: Path) -> tuple[dict[str, Any], dict[str, dict[str, Any]], dict[str, dict[str, Any]], dict[str, Any]]:
    common_rules = load_yaml_file(repo_root / "rules" / "common.yaml")
    searches = reg.load_searches(repo_root)
    search_by_line: dict[str, dict[str, Any]] = {}
    model_rules_by_line: dict[str, dict[str, Any]] = {}
    for sid, scfg in searches.items():
        line = str(scfg.get("line") or sid)
        search_by_line.setdefault(line, scfg)
        mpath = reg.resolve_model_rules_path(repo_root, str(scfg["model_rules"]))
        if mpath.exists():
            model_rules_by_line[line] = load_yaml_file(mpath)
    scoring_cfg = reg.load_scoring_config(repo_root)
    return common_rules, search_by_line, model_rules_by_line, scoring_cfg


def build_triage_plan(
    repo_root: Path,
    *,
    search_filter: str | None = None,
    lots_filter: set[str] | None = None,
    decisions_filter: set[str] | None = None,
    trim_only: bool = False,
    allow_suspended: bool = False,
) -> dict[str, Any]:
    common_rules, search_by_line, model_rules_by_line, scoring_cfg = _load_line_configs(repo_root)
    searches = reg.load_searches(repo_root)
    vehicles = reg.load_all_vehicles(repo_root)
    lots = reg.load_all_lots(repo_root)

    va_cfg = scoring_cfg.get("value_assessment") or {}
    decl_yr = int(va_cfg.get("default_declaration_year", 2027))
    cliff = int((va_cfg.get("customs_georgia") or {}).get("excise_age_cliff", 6))

    allowed_decisions = decisions_filter or {"new", "watching", "bidding"}
    targets: list[dict[str, Any]] = []

    for lid in sorted(lots.keys()):
        if lots_filter and lid not in lots_filter:
            continue
        lot = lots[lid]
        line = str(lot.get("line") or "")
        scfg = searches.get(search_filter) if search_filter else search_by_line.get(line)
        if search_filter and (scfg is None or line != str(scfg.get("line") or search_filter)):
            continue
        if scfg is None:
            continue

        dec = str(lot.get("decision") or "new")
        astate = str(lot.get("auction_state") or "upcoming")
        if dec not in allowed_decisions or astate in reg.FINAL_AUCTION_STATES or astate == "disappeared":
            continue

        is_active_search = str(scfg.get("status") or "active") == "active"
        if not is_active_search and not allow_suspended and dec not in ("watching", "bidding"):
            continue

        vin = str(lot["vin"]).upper()
        vobj = vehicles.get(vin)
        if vobj is None:
            continue
        veh = vobj.get("vehicle") or {}

        # Skip `new` lots already deactivated by current search criteria (e.g. already confirmed SE/SEL)
        ok_criteria, _reasons = reg.evaluate_lot_against_search(vobj, lot, scfg, common_rules)
        if not ok_criteria and dec == "new":
            continue

        needs: list[str] = []
        cur_trim = veh.get("trim")
        if not cur_trim or str(cur_trim).strip().lower() == "unknown":
            needs.append("confirm_trim")

        yr = veh.get("year")
        cur_mfg = veh.get("manufacture_year")
        if not trim_only and yr is not None and (decl_yr - int(yr)) >= cliff and cur_mfg is None:
            needs.append("confirm_manufacture_year")

        if not needs:
            continue

        mrules = model_rules_by_line.get(line) or {}
        positions = [int(p) for p in (mrules.get("vin_positions") or [])]
        vin_code = "".join(vin[p - 1] for p in positions) if len(vin) == 17 and positions else None
        vmap_entry = (mrules.get("vin_map") or {}).get(vin_code) if vin_code else None
        possible_trims = list(vmap_entry.get("possible_trims") or []) if isinstance(vmap_entry, dict) else []
        rule_hint = vmap_entry.get("note") if isinstance(vmap_entry, dict) else None
        allowed_trims = sorted(set(_allowed_trims_for_line(mrules, scfg).values()))
        tcfg = scfg.get("trims") or {}

        targets.append({
            "lot_id": lid,
            "vin": vin,
            "line": line,
            "search_id": scfg.get("id") or line,
            "decision": dec,
            "auction_state": astate,
            "year": yr,
            "mileage_k": (lot.get("listing") or {}).get("mileage_k"),
            "current_trim": cur_trim,
            "current_manufacture_year": cur_mfg,
            "needs": needs,
            "vin_code": vin_code,
            "possible_trims": possible_trims,
            "allowed_trims": allowed_trims,
            "target_trims": list(tcfg.get("include") or []),
            "excluded_trims": list(tcfg.get("exclude") or []),
            "rule_hint": rule_hint,
            "url": lot.get("url"),
        })

    return {
        "schema_version": 1,
        "generated_at": reg.utc_now_iso(),
        "declaration_year": decl_yr,
        "excise_age_cliff": cliff,
        "total_targets": len(targets),
        "need_trim_count": sum(1 for t in targets if "confirm_trim" in t["needs"]),
        "need_mfg_year_count": sum(1 for t in targets if "confirm_manufacture_year" in t["needs"]),
        "targets": targets,
    }


def apply_triage_observations(
    repo_root: Path,
    observations: list[dict[str, Any]],
    *,
    observed_at: str | None = None,
    write: bool = False,
    force: bool = False,
) -> dict[str, Any]:
    """Atomically validate and apply passport triage observations ONLY to `registry/vehicles/`.

    Never modifies owner `decision` or ANY YAML field of `registry/lots/` (desire, passport warnings,
    and out-of-criteria deactivation are pure derived projections in `tools/registry.py`).
    """
    common_rules, search_by_line, model_rules_by_line, scoring_cfg = _load_line_configs(repo_root)

    vehicles = reg.load_all_vehicles(repo_root)
    lots = reg.load_all_lots(repo_root)
    lots_by_vin: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for lobj in lots.values():
        lots_by_vin[str(lobj["vin"]).upper()].append(lobj)

    now_iso = observed_at or reg.utc_now_iso()

    # Phase 1: Validate ALL observations atomically on working copies via `reg.apply_vehicle_facts()`
    working_vehicles: dict[str, dict[str, Any]] = {}
    validated: list[dict[str, Any]] = []
    for idx, obs in enumerate(observations):
        if not isinstance(obs, dict):
            raise ValueError(f"Observation #{idx}: expected object, got {type(obs).__name__}")
        raw_lid = str(obs.get("lot_id") or "").strip() or None
        raw_vin = str(obs.get("vin") or "").strip().upper() or None
        if not raw_lid and not raw_vin:
            raise ValueError(f"Observation #{idx}: at least one of `lot_id` or `vin` is required")

        lot_obj = lots.get(raw_lid) if raw_lid else None
        if raw_lid and lot_obj is None:
            raise ValueError(f"Observation #{idx}: lot `{raw_lid}` not found in registry/lots/")
        if lot_obj is not None:
            lot_vin = str(lot_obj["vin"]).upper()
            if raw_vin and raw_vin != lot_vin:
                raise ValueError(f"Observation #{idx}: lot `{raw_lid}` belongs to VIN `{lot_vin}`, got `{raw_vin}`")
            vin = lot_vin
        else:
            vin = str(raw_vin)

        if vin not in vehicles:
            raise ValueError(f"Observation #{idx}: vehicle VIN `{vin}` not found in registry/vehicles/")

        v_copy = working_vehicles.get(vin)
        if v_copy is None:
            v_copy = json.loads(json.dumps(vehicles[vin]))
            working_vehicles[vin] = v_copy

        line = str(v_copy.get("line") or "")
        mrules = model_rules_by_line.get(line) or {}
        scfg = search_by_line.get(line)

        raw_trim = obs.get("confirmed_trim") if "confirmed_trim" in obs else obs.get("trim")
        raw_mfg_date = str(obs.get("manufacture_date_raw") or "").strip() or None
        if raw_mfg_date and raw_mfg_date.lower() in ("null", "none", "-", "—"):
            raw_mfg_date = None
        raw_mfg_yr = obs.get("manufacture_year")
        raw_body = str(obs.get("body") or "").strip() or None
        raw_drive = str(obs.get("drive") or "").strip() or None
        evidence = str(obs.get("evidence") or "").strip() or None

        facts: dict[str, Any] = {}
        if raw_trim not in (None, "", "null", "None", "-", "—"):
            facts["trim"] = raw_trim
        if raw_mfg_yr not in (None, "", "null", "None", "-", "—"):
            facts["manufacture_year"] = raw_mfg_yr
        if raw_mfg_date is not None:
            facts["manufacture_date_raw"] = raw_mfg_date
        if raw_body is not None:
            facts["body"] = raw_body
        if raw_drive is not None:
            facts["drive"] = raw_drive

        trim_source = _infer_triage_trim_source(obs.get("source"), evidence)
        field_sources: dict[str, str] = {}
        if "manufacture_year" in facts or "manufacture_date_raw" in facts:
            field_sources["manufacture_year"] = "door_sticker"
            field_sources["manufacture_date_raw"] = "door_sticker"

        old_veh = dict(v_copy.get("vehicle") or {})
        apply_res = {"changed": False, "applied": {}, "skipped_lower_precedence": {}, "warnings": []}
        if facts:
            apply_res = reg.apply_vehicle_facts(
                v_copy,
                facts=facts,
                source=trim_source,
                actor="triage",
                observed_at=now_iso,
                model_rules=mrules,
                search_cfg=scfg,
                scoring_cfg=scoring_cfg,
                lot_id=raw_lid,
                evidence=evidence,
                allow_same_rank_overwrite=bool(force),
                field_sources=field_sources,
            )

        validated.append({
            "vin": vin,
            "lot_id": raw_lid,
            "line": line,
            "old_veh": old_veh,
            "apply_res": apply_res,
            "evidence": evidence,
            "source": trim_source,
        })

    # Phase 2: All items valid — build report & commit ONLY to registry/vehicles/ + re-render views
    updated_vehicles: list[dict[str, Any]] = []
    lot_outcomes: list[dict[str, Any]] = []
    touched_vins: set[str] = set()
    rerendered_lids: set[str] = set()

    for vin, v_copy in working_vehicles.items():
        v_copy["_notes"] = vehicles[vin].get("_notes")
        vehicles[vin] = v_copy

    for item in validated:
        vin = item["vin"]
        line = item["line"]
        vobj = vehicles[vin]
        veh = vobj.get("vehicle") or {}
        old_veh = item["old_veh"]
        veh_changed = bool(item["apply_res"]["changed"])
        if veh_changed:
            touched_vins.add(vin)

        old_trim = old_veh.get("trim")
        old_mfg = old_veh.get("manufacture_year")
        updated_vehicles.append({
            "vin": vin,
            "line": line,
            "changed": veh_changed,
            "source": item["source"],
            "trim": f"{old_trim} -> {veh.get('trim')}" if old_trim != veh.get("trim") else veh.get("trim"),
            "manufacture_year": f"{old_mfg} -> {veh.get('manufacture_year')}" if old_mfg != veh.get("manufacture_year") else veh.get("manufacture_year"),
            "manufacture_date_raw": veh.get("manufacture_date_raw") or old_veh.get("manufacture_date_raw"),
            "evidence": item["evidence"],
            "skipped_lower_precedence": item["apply_res"]["skipped_lower_precedence"],
        })

        scfg = search_by_line.get(line)
        sibs = lots_by_vin.get(vin, [])
        for ldata in sibs:
            lid = ldata["lot_id"]
            dec = str(ldata.get("decision") or "new")
            ok_criteria = True
            fail_reasons: list[str] = []
            if scfg is not None:
                ok_criteria, fail_reasons = reg.evaluate_lot_against_search(vobj, ldata, scfg, common_rules)

            outcome = "kept_active" if ok_criteria else "deactivated_out_of_criteria"
            requires_owner_decision = (not ok_criteria) and dec in ("watching", "bidding")
            d_proj = reg.compute_lot_desire(vobj, ldata, scoring_cfg)
            if veh_changed:
                rerendered_lids.add(lid)

            lot_outcomes.append({
                "lot_id": lid,
                "vin": vin,
                "line": line,
                "decision": dec,
                "auction_state": ldata.get("auction_state"),
                "trim": veh.get("trim"),
                "manufacture_year": veh.get("manufacture_year"),
                "manufacture_date_raw": veh.get("manufacture_date_raw"),
                "d_display": (d_proj or {}).get("d_display"),
                "outcome": outcome,
                "out_of_criteria_reasons": fail_reasons,
                "requires_owner_decision": requires_owner_decision,
            })

    if write and touched_vins:
        for vin in sorted(touched_vins):
            reg.save_vehicle_card(repo_root, vehicles[vin], lots_by_vin.get(vin, []), scoring_cfg=scoring_cfg)
            reg.rerender_lots_for_vin(repo_root, vin, vehicles=vehicles, lots_by_vin=lots_by_vin, scoring_cfg=scoring_cfg)
        reg.write_board(repo_root, generated_at=now_iso, sync_vehicles=False)

    return {
        "schema_version": 1,
        "status": "ok",
        "observed_at": now_iso,
        "written": bool(write and touched_vins),
        "vehicles_updated_count": len(touched_vins),
        "lots_updated_count": len(rerendered_lids),
        "kept_active_count": sum(1 for x in lot_outcomes if x["outcome"] == "kept_active"),
        "deactivated_count": sum(1 for x in lot_outcomes if x["outcome"] == "deactivated_out_of_criteria"),
        "vehicles": updated_vehicles,
        "lots": lot_outcomes,
    }


def _git_commit_triage(repo_root: Path, report: dict[str, Any], *, push: bool) -> bool:
    def _run(cmd: list[str]) -> subprocess.CompletedProcess[str]:
        return subprocess.run(cmd, cwd=str(repo_root), text=True, capture_output=True, check=True)

    cur_branch = _run(["git", "rev-parse", "--abbrev-ref", "HEAD"]).stdout.strip()
    if cur_branch != "main":
        _run(["git", "checkout", "main"])
    _run(["git", "add", "--", "registry/", "BOARD.md"])
    staged = _run(["git", "diff", "--cached", "--name-only"]).stdout.strip()
    if not staged:
        return False
    subject = (
        f"Passport triage: {report['vehicles_updated_count']} vehicles "
        f"(active: {report['kept_active_count']}, deactivated: {report['deactivated_count']})"
    )
    _run(["git", "commit", "-m", subject])
    _run(["git", "fetch", "origin"])
    behind = int(_run(["git", "rev-list", "--count", "HEAD..origin/main"]).stdout.strip() or "0")
    if behind > 0:
        _run(["git", "rebase", "origin/main"])
    if push:
        _run(["git", "push", "origin", "main"])
    return True


def fetch_triage_photos(
    targets: list[dict[str, Any]],
    *,
    out_dir: Path,
    max_photos: int = 20,
    timeout: float = thumbs.DEFAULT_TIMEOUT_SEC,
    delay_sec: float = 0.2,
    vinscan_fetcher: thumbs.HtmlFetcherFn | None = None,
    bid_rider_fetcher: thumbs.HtmlFetcherFn | None = None,
    bytes_fetcher: thumbs.BytesFetcherFn | None = None,
) -> dict[str, Any]:
    """Download high-res gallery photos for triage targets via VinScan.ge / Bid Rider SSR (no browser)."""
    vs_fetch = vinscan_fetcher or (lambda v: thumbs.default_fetch_vinscan_html(v, timeout=timeout))
    br_fetch = bid_rider_fetcher or (lambda v: thumbs.default_fetch_bid_rider_html(v, timeout=timeout))
    img_fetch = bytes_fetcher or (lambda u: thumbs.default_fetch_bytes(u, timeout=timeout))

    out_dir = out_dir.resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    limit = max(1, int(max_photos))
    results: list[dict[str, Any]] = []

    for idx, t in enumerate(targets):
        if idx > 0 and delay_sec > 0:
            time.sleep(delay_sec)

        lid = str(t["lot_id"]).strip()
        vin = str(t["vin"]).strip().upper()
        bidcars_url = t.get("url")

        vs_parsed: dict[str, Any] = {"status": "not_found", "photos": [], "reason": None}
        br_parsed: dict[str, Any] = {"status": "not_found", "photos": [], "reason": None}
        chosen: dict[str, Any] | None = None

        try:
            http_code, html_text = vs_fetch(vin)
            if http_code == 200:
                vs_parsed = thumbs.parse_vinscan_gallery_html(
                    html_text,
                    expected_vin=vin,
                    expected_lot_id=lid,
                )
            else:
                vs_parsed = {
                    "status": "not_found" if http_code == 404 else "http_error",
                    "photos": [],
                    "reason": f"VinScan.ge returned HTTP {http_code}",
                }
        except Exception as exc:
            vs_parsed = {
                "status": "network_error",
                "photos": [],
                "reason": f"VinScan.ge error: {type(exc).__name__}: {exc}",
            }

        if vs_parsed.get("status") == "ok" and vs_parsed.get("photos"):
            chosen = vs_parsed
        else:
            try:
                br_code, br_html = br_fetch(vin)
                if br_code == 200:
                    br_parsed = thumbs.parse_bid_rider_gallery_html(
                        br_html,
                        expected_vin=vin,
                        expected_lot_id=lid,
                    )
                else:
                    br_parsed = {
                        "status": "not_found" if br_code == 404 else "http_error",
                        "photos": [],
                        "reason": f"Bid Rider returned HTTP {br_code}",
                    }
            except Exception as exc:
                br_parsed = {
                    "status": "network_error",
                    "photos": [],
                    "reason": f"Bid Rider error: {type(exc).__name__}: {exc}",
                }

            if br_parsed.get("status") == "ok" and br_parsed.get("photos"):
                chosen = br_parsed

        if chosen is None:
            statuses = {vs_parsed.get("status"), br_parsed.get("status")}
            status = "lot_mismatch" if "lot_mismatch" in statuses else "no_photos"
            reasons = [r for r in (vs_parsed.get("reason"), br_parsed.get("reason")) if r]
            results.append({
                "lot_id": lid,
                "vin": vin,
                "status": status,
                "source": None,
                "found_photos": 0,
                "downloaded_count": 0,
                "files": [],
                "bidcars_url": bidcars_url,
                "reason": "; ".join(reasons) or "No gallery photos found in VinScan.ge or Bid Rider SSR",
            })
            continue

        photos = list(chosen.get("photos") or [])[:limit]
        lot_dir = out_dir / lid
        lot_dir.mkdir(parents=True, exist_ok=True)
        for stale in lot_dir.glob("*"):
            if stale.is_file() and re.match(r"^\d{2,3}\.(?:jpg|jpeg|png|webp|gif)$", stale.name, re.I):
                stale.unlink()

        saved_files: list[str] = []
        failed_count = 0
        for p_entry in photos:
            saved = False
            for cand_url in p_entry.get("urls") or []:
                try:
                    raw_bytes = img_fetch(cand_url)
                except Exception:
                    continue
                ext = thumbs.detect_image_ext(raw_bytes)
                if not ext:
                    continue
                fpath = lot_dir / f"{len(saved_files) + 1:02d}{ext}"
                fpath.write_bytes(raw_bytes)
                saved_files.append(str(fpath))
                saved = True
                break
            if not saved:
                failed_count += 1

        results.append({
            "lot_id": lid,
            "vin": vin,
            "status": "ok" if saved_files else "download_failed",
            "source": chosen.get("source"),
            "found_photos": len(chosen.get("photos") or []),
            "downloaded_count": len(saved_files),
            "failed_downloads": failed_count,
            "files": saved_files,
            "bidcars_url": bidcars_url,
            "reason": None if saved_files else "All candidate photo downloads failed",
        })

    ok_count = sum(1 for r in results if r["status"] == "ok")
    return {
        "schema_version": 1,
        "generated_at": reg.utc_now_iso(),
        "out_dir": str(out_dir),
        "total_lots": len(results),
        "ok_count": ok_count,
        "missing_count": len(results) - ok_count,
        "lots": results,
    }


def _resolve_fetch_targets(repo_root: Path, args: argparse.Namespace) -> list[dict[str, Any]]:
    if args.plan:
        plan_data = json.loads(Path(args.plan).read_text(encoding="utf-8"))
        targets = plan_data.get("targets")
        if not isinstance(targets, list):
            raise ValueError(f"{args.plan}: expected JSON object with `targets` list")
        return targets

    lots_filter = _parse_list_arg(args.lots)
    if lots_filter:
        all_lots = reg.load_all_lots(repo_root)
        targets: list[dict[str, Any]] = []
        for lid in sorted(lots_filter):
            lobj = all_lots.get(lid)
            if lobj is None:
                raise ValueError(f"Lot `{lid}` not found in registry/lots/")
            targets.append({
                "lot_id": lid,
                "vin": str(lobj["vin"]).upper(),
                "url": lobj.get("url"),
            })
        return targets

    plan = build_triage_plan(
        repo_root,
        search_filter=args.search,
        lots_filter=None,
        decisions_filter=_parse_list_arg(args.decision),
        trim_only=bool(args.trim_only),
        allow_suspended=bool(args.allow_suspended),
    )
    return list(plan.get("targets") or [])


def cmd_plan(args: argparse.Namespace) -> int:
    repo_root = Path(args.repo_root).resolve()
    plan = build_triage_plan(
        repo_root,
        search_filter=args.search,
        lots_filter=_parse_list_arg(args.lots),
        decisions_filter=_parse_list_arg(args.decision),
        trim_only=bool(args.trim_only),
        allow_suspended=bool(args.allow_suspended),
    )
    payload = json.dumps(plan, ensure_ascii=False, indent=2) + "\n"
    if args.out:
        Path(args.out).write_text(payload, encoding="utf-8", newline="\n")
    print(payload, end="")
    return EXIT_OK


def cmd_fetch_photos(args: argparse.Namespace) -> int:
    repo_root = Path(args.repo_root).resolve()
    targets = _resolve_fetch_targets(repo_root, args)
    manifest = fetch_triage_photos(
        targets,
        out_dir=Path(args.out_dir),
        max_photos=int(args.max_photos),
        timeout=float(args.timeout),
        delay_sec=float(args.delay),
    )
    payload = json.dumps(manifest, ensure_ascii=False, indent=2) + "\n"
    if args.out:
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(payload, encoding="utf-8", newline="\n")
    print(payload, end="")
    return EXIT_OK


def cmd_apply(args: argparse.Namespace) -> int:
    repo_root = Path(args.repo_root).resolve()
    obs_paths = [Path(p) for p in args.obs]
    observed_at, obs_rows = load_triage_observations(obs_paths)
    do_write = bool(args.write and not args.dry_run)
    report = apply_triage_observations(
        repo_root,
        obs_rows,
        observed_at=observed_at,
        write=do_write,
        force=bool(args.force),
    )
    report["committed"] = False
    if do_write and args.commit:
        report["committed"] = _git_commit_triage(repo_root, report, push=bool(args.push))
    payload = json.dumps(report, ensure_ascii=False, indent=2) + "\n"
    if args.out:
        Path(args.out).write_text(payload, encoding="utf-8", newline="\n")
    print(payload, end="")
    return EXIT_OK


def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Post-MONITOR passport triage CLI for Auctioneer (TRIAGE.md).")
    p.add_argument("--repo-root", default=str(REPO_ROOT_DEFAULT), help="Path to auctioneer repo root")
    sub = p.add_subparsers(dest="command", required=True)

    sp_plan = sub.add_parser("plan", help="List active lots needing visual/sticker trim or manufacture_year verification.")
    sp_plan.add_argument("--search", default=None, help="Filter by search id (e.g. vw-tiguan-2021-2021)")
    sp_plan.add_argument("--lots", default=None, help="Comma/space-separated lot_id(s)")
    sp_plan.add_argument("--decision", default=None, help="Comma/space-separated decision filter (default: new,watching,bidding)")
    sp_plan.add_argument("--trim-only", action="store_true", help="Only list lots with unknown trim (skip mfg_year-only targets)")
    sp_plan.add_argument("--allow-suspended", action="store_true", help="Include new lots from suspended searches")
    sp_plan.add_argument("--out", default=None, help="Optional output path for triage plan JSON")
    sp_plan.set_defaults(func=cmd_plan)

    sp_fetch = sub.add_parser(
        "fetch-photos",
        help="Download high-res SSR gallery photos (VinScan.ge / Bid Rider) into a scratch directory without a browser.",
    )
    sp_fetch.add_argument("--plan", default=None, help="Path to triage_plan.json from `triage.py plan`")
    sp_fetch.add_argument("--search", default=None, help="Filter by search id (used when --plan and --lots are omitted)")
    sp_fetch.add_argument("--lots", default=None, help="Comma/space-separated lot_id(s) to fetch directly from registry")
    sp_fetch.add_argument("--decision", default=None, help="Comma/space-separated decision filter (used when --plan/--lots omitted)")
    sp_fetch.add_argument("--trim-only", action="store_true", help="Only fetch lots with unknown trim (used when --plan/--lots omitted)")
    sp_fetch.add_argument("--allow-suspended", action="store_true", help="Include new lots from suspended searches")
    sp_fetch.add_argument("--out-dir", required=True, help="Output directory for downloaded photos (use scratch/TEMP, never repo)")
    sp_fetch.add_argument("--max-photos", type=int, default=20, help="Maximum photos to download per lot (default: 20)")
    sp_fetch.add_argument("--timeout", type=float, default=thumbs.DEFAULT_TIMEOUT_SEC, help="HTTP timeout in seconds")
    sp_fetch.add_argument("--delay", type=float, default=0.2, help="Polite delay between lots in seconds (default: 0.2)")
    sp_fetch.add_argument("--out", default=None, help="Optional output path for photo manifest JSON")
    sp_fetch.set_defaults(func=cmd_fetch_photos)

    sp_apply = sub.add_parser("apply", help="Apply JSON/TSV passport triage observations to registry/vehicles/ and rebuild BOARD.md.")
    sp_apply.add_argument("--obs", required=True, nargs="+", help="Path(s) to triage observations JSON or TSV")
    sp_apply.add_argument("--write", action="store_true", help="Persist updates to registry/ and BOARD.md")
    sp_apply.add_argument("--dry-run", action="store_true", help="Validate and preview outcomes without writing files")
    sp_apply.add_argument("--force", action="store_true", help="Allow overwriting an equal-rank triage fact with new evidence")
    sp_apply.add_argument("--commit", action="store_true", help="Commit changes to main (requires --write)")
    sp_apply.add_argument("--push", action="store_true", help="Push main after commit (requires --commit)")
    sp_apply.add_argument("--out", default=None, help="Optional output path for triage report JSON")
    sp_apply.set_defaults(func=cmd_apply)

    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except Exception as exc:
        print(f"[error] {type(exc).__name__}: {exc}", file=sys.stderr)
        return EXIT_ERROR


if __name__ == "__main__":
    sys.exit(main())
