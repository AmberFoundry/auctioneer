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
  plan    List active lots requiring visual/sticker trim or manufacture_year verification.
  apply   Validate and apply JSON/TSV triage observations to registry/vehicles/, recompute D,
          rebuild BOARD.md, and optionally commit/push to main.
"""

from __future__ import annotations

import argparse
import csv
import json
import re
import subprocess
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT_DEFAULT = SCRIPT_DIR.parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from mini_yaml import load_yaml_file  # noqa: E402
import monitor  # noqa: E402
import registry as reg  # noqa: E402
import scoring as sc  # noqa: E402

EXIT_OK = 0
EXIT_ERROR = 1

MFG_DATE_MM_YYYY_RE = re.compile(r"^\s*(\d{1,2})\s*[/.\-]\s*(20\d{2})\s*$")
MFG_DATE_MM_YY_RE = re.compile(r"^\s*(\d{1,2})\s*[/.\-]\s*(\d{2})\s*$")
MFG_DATE_YYYY_MM_RE = re.compile(r"^\s*(20\d{2})\s*[/.\-]\s*(\d{1,2})\s*$")
MFG_DATE_YEAR_ONLY_RE = re.compile(r"^\s*(20\d{2})\s*$")

UNKNOWN_VIN_QUESTION_SUBSTR = "Неизвестный/низкоуверенный код VIN"
MFG_2020_WARNING_PREFIX = "Фактический год выпуска "


def _parse_list_arg(raw: str | None) -> set[str] | None:
    if not raw:
        return None
    tokens = [t.strip() for t in re.split(r"[,\s]+", raw.strip()) if t.strip()]
    return set(tokens) or None


def parse_manufacture_year(raw_year: Any, raw_date: str | None = None) -> int | None:
    """Parse manufacture year from integer/string or raw door-jamb date (e.g. `03/21`, `11/2020`)."""
    if raw_year not in (None, "", "null", "None", "-", "—"):
        yr = int(str(raw_year).strip())
        if not (2010 <= yr <= 2035):
            raise ValueError(f"manufacture_year out of range: {yr}")
        return yr
    if not raw_date:
        return None
    s = str(raw_date).strip()
    if not s or s.lower() in ("null", "none", "-", "—", "unknown", "unreadable"):
        return None
    m = MFG_DATE_MM_YYYY_RE.match(s)
    if m:
        month, yr = int(m.group(1)), int(m.group(2))
        if not (1 <= month <= 12):
            raise ValueError(f"Invalid month in manufacture_date_raw: {raw_date!r}")
        return yr
    m = MFG_DATE_MM_YY_RE.match(s)
    if m:
        month, yy = int(m.group(1)), int(m.group(2))
        if not (1 <= month <= 12):
            raise ValueError(f"Invalid month in manufacture_date_raw: {raw_date!r}")
        return 2000 + yy
    m = MFG_DATE_YYYY_MM_RE.match(s)
    if m:
        yr, month = int(m.group(1)), int(m.group(2))
        if not (1 <= month <= 12):
            raise ValueError(f"Invalid month in manufacture_date_raw: {raw_date!r}")
        return yr
    m = MFG_DATE_YEAR_ONLY_RE.match(s)
    if m:
        return int(m.group(1))
    raise ValueError(f"Cannot parse manufacture year from manufacture_date_raw={raw_date!r}")


def _allowed_trims_for_line(model_rules: dict[str, Any], search_cfg: dict[str, Any] | None) -> dict[str, str]:
    """Return case-insensitive lookup `{lower_trim: canonical_trim}` for a model line."""
    out: dict[str, str] = {}

    def _add(val: Any) -> None:
        s = str(val or "").strip()
        if s and s.lower() != "unknown":
            out.setdefault(s.lower(), s)

    vpic_cfg = model_rules.get("vpic") or {}
    for t in vpic_cfg.get("known_trims") or []:
        _add(t)
    for entry in (model_rules.get("vin_map") or {}).values():
        if not isinstance(entry, dict):
            continue
        _add(entry.get("trim"))
        for pt in entry.get("possible_trims") or []:
            _add(pt)
    if search_cfg:
        tcfg = search_cfg.get("trims") or {}
        for t in tcfg.get("include") or []:
            _add(t)
        for t in tcfg.get("exclude") or []:
            _add(t)
    return out


def normalize_confirmed_trim(
    raw_trim: Any,
    model_rules: dict[str, Any],
    search_cfg: dict[str, Any] | None,
) -> str | None:
    """Validate and normalize a confirmed trim against line aliases + allowed trims."""
    if raw_trim is None:
        return None
    s = str(raw_trim).strip()
    if not s or s.lower() in ("null", "none", "-", "—"):
        return None
    if s.lower() == "unknown":
        return "unknown"

    aliases: dict[str, str] = {}
    for src in (model_rules.get("trim_aliases") or {}, (model_rules.get("vpic") or {}).get("trim_aliases") or {}):
        if isinstance(src, dict):
            for k, v in src.items():
                aliases[str(k).strip().lower()] = str(v).strip()

    mapped = aliases.get(s.lower(), s)
    allowed = _allowed_trims_for_line(model_rules, search_cfg)
    canonical = allowed.get(mapped.lower())
    if canonical is None:
        valid_list = sorted(set(allowed.values()))
        raise ValueError(
            f"Unknown trim `{s}` for line `{model_rules.get('id')}`. Allowed trims: {valid_list}"
        )
    return canonical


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
    scoring_cfg = sc.load_scoring_config(repo_root)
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
) -> dict[str, Any]:
    """Atomically validate and apply passport triage observations without touching `decision`."""
    common_rules, search_by_line, model_rules_by_line, scoring_cfg = _load_line_configs(repo_root)
    profiles = scoring_cfg.get("profiles") or {}
    va_cfg = scoring_cfg.get("value_assessment") or {}
    decl_yr = int(va_cfg.get("default_declaration_year", 2027))
    cliff = int((va_cfg.get("customs_georgia") or {}).get("excise_age_cliff", 6))

    vehicles = reg.load_all_vehicles(repo_root)
    lots = reg.load_all_lots(repo_root)
    lots_by_vin: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for lobj in lots.values():
        lots_by_vin[str(lobj["vin"]).upper()].append(lobj)

    now_iso = observed_at or reg.utc_now_iso()

    # Phase 1: Validate ALL observations atomically before mutating anything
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

        vobj = vehicles.get(vin)
        if vobj is None:
            raise ValueError(f"Observation #{idx}: vehicle VIN `{vin}` not found in registry/vehicles/")

        line = str(vobj.get("line") or "")
        mrules = model_rules_by_line.get(line) or {}
        scfg = search_by_line.get(line)

        raw_trim = obs.get("confirmed_trim") if "confirmed_trim" in obs else obs.get("trim")
        norm_trim = normalize_confirmed_trim(raw_trim, mrules, scfg)

        raw_mfg_date = str(obs.get("manufacture_date_raw") or "").strip() or None
        if raw_mfg_date and raw_mfg_date.lower() in ("null", "none", "-", "—"):
            raw_mfg_date = None
        norm_mfg_year = parse_manufacture_year(obs.get("manufacture_year"), raw_mfg_date)

        raw_body = str(obs.get("body") or "").strip() or None
        raw_drive = str(obs.get("drive") or "").strip() or None
        evidence = str(obs.get("evidence") or "").strip() or None

        validated.append({
            "vin": vin,
            "lot_id": raw_lid,
            "line": line,
            "confirmed_trim": norm_trim,
            "manufacture_year": norm_mfg_year,
            "manufacture_date_raw": raw_mfg_date,
            "body": raw_body,
            "drive": raw_drive,
            "evidence": evidence,
        })

    # Phase 2: Apply updates to vehicles and linked lots
    updated_vehicles: list[dict[str, Any]] = []
    lot_outcomes: list[dict[str, Any]] = []
    touched_vins: set[str] = set()
    touched_lids: set[str] = set()

    for item in validated:
        vin = item["vin"]
        line = item["line"]
        vobj = vehicles[vin]
        veh = vobj.setdefault("vehicle", {})

        old_trim = veh.get("trim")
        old_mfg = veh.get("manufacture_year")
        old_mfg_raw = veh.get("manufacture_date_raw")
        veh_changed = False

        if item["confirmed_trim"] is not None and veh.get("trim") != item["confirmed_trim"]:
            veh["trim"] = item["confirmed_trim"]
            veh_changed = True
        if item["manufacture_year"] is not None and veh.get("manufacture_year") != item["manufacture_year"]:
            veh["manufacture_year"] = item["manufacture_year"]
            veh_changed = True
        if item["manufacture_date_raw"] is not None and veh.get("manufacture_date_raw") != item["manufacture_date_raw"]:
            veh["manufacture_date_raw"] = item["manufacture_date_raw"]
            veh_changed = True
        if item["body"] is not None and veh.get("body") != item["body"]:
            veh["body"] = item["body"]
            veh_changed = True
        if item["drive"] is not None and veh.get("drive") != item["drive"]:
            veh["drive"] = item["drive"]
            veh_changed = True

        if veh_changed:
            touched_vins.add(vin)

        updated_vehicles.append({
            "vin": vin,
            "line": line,
            "changed": veh_changed,
            "trim": f"{old_trim} -> {veh.get('trim')}" if old_trim != veh.get("trim") else veh.get("trim"),
            "manufacture_year": f"{old_mfg} -> {veh.get('manufacture_year')}" if old_mfg != veh.get("manufacture_year") else veh.get("manufacture_year"),
            "manufacture_date_raw": veh.get("manufacture_date_raw") or old_mfg_raw,
            "evidence": item["evidence"],
        })

        scfg = search_by_line.get(line)
        profile = profiles.get(line)
        sibs = lots_by_vin.get(vin, [])

        for ldata in sibs:
            lid = ldata["lot_id"]
            dec = str(ldata.get("decision") or "new")
            lot_changed = False

            # Update open_questions: clear resolved unknown_vin, add >6y customs warning if mfg_year triggers cliff
            oqs = list(ldata.get("open_questions") or [])
            new_oqs = list(oqs)
            if veh.get("trim") and str(veh.get("trim")).lower() != "unknown":
                new_oqs = [q for q in new_oqs if UNKNOWN_VIN_QUESTION_SUBSTR not in str(q)]

            mfg_yr = veh.get("manufacture_year")
            if mfg_yr is not None:
                # Replace any previous mfg-cliff warning before re-evaluating
                new_oqs = [q for q in new_oqs if not str(q).startswith(MFG_2020_WARNING_PREFIX)]
                if (decl_yr - int(mfg_yr)) > cliff:
                    raw_tag = f" (шильдик `{veh['manufacture_date_raw']}`)" if veh.get("manufacture_date_raw") else ""
                    new_oqs.append(
                        f"{MFG_2020_WARNING_PREFIX}{mfg_yr}{raw_tag}: при декларировании в {decl_yr} г. возраст > {cliff} лет, тройной акциз Грузии (+~$2 300)."
                    )

            if new_oqs != oqs:
                ldata["open_questions"] = new_oqs
                lot_changed = True

            ok_criteria = True
            fail_reasons: list[str] = []
            if scfg is not None:
                ok_criteria, fail_reasons = reg.evaluate_lot_against_search(vobj, ldata, scfg, common_rules)

            outcome = "kept_active"
            requires_owner_decision = False
            new_d_display = (ldata.get("desire") or {}).get("d_display")

            if ok_criteria:
                if profile is not None:
                    eff_trim = None if veh.get("trim") in (None, "", "unknown") else veh.get("trim")
                    d_res = sc.compute_desirability(
                        profile=profile,
                        year=veh.get("year"),
                        trim=eff_trim,
                        engine=veh.get("engine"),
                        mileage_k=(ldata.get("listing") or {}).get("mileage_k"),
                        confirmed_packages=veh.get("confirmed_packages") or [],
                    )
                    d_res["computed_at"] = now_iso
                    old_d_cmp = {k: v for k, v in (ldata.get("desire") or {}).items() if k != "computed_at"}
                    new_d_cmp = {k: v for k, v in d_res.items() if k != "computed_at"}
                    if old_d_cmp != new_d_cmp:
                        ldata["desire"] = d_res
                        lot_changed = True
                    new_d_display = d_res.get("d_display")
            else:
                outcome = "deactivated_out_of_criteria"
                if dec in ("watching", "bidding"):
                    requires_owner_decision = True
                # Clear stale provisional D when confirmed trim is not scored in this profile
                if profile is not None:
                    scored_trims = set((profile.get("trim_by_year") or {}).keys())
                    if veh.get("trim") not in scored_trims and ldata.get("desire") is not None:
                        ldata["desire"] = None
                        new_d_display = None
                        lot_changed = True

            if lot_changed or veh_changed:
                touched_lids.add(lid)

            lot_outcomes.append({
                "lot_id": lid,
                "vin": vin,
                "line": line,
                "decision": dec,
                "auction_state": ldata.get("auction_state"),
                "trim": veh.get("trim"),
                "manufacture_year": veh.get("manufacture_year"),
                "manufacture_date_raw": veh.get("manufacture_date_raw"),
                "d_display": new_d_display,
                "outcome": outcome,
                "out_of_criteria_reasons": fail_reasons,
                "requires_owner_decision": requires_owner_decision,
            })

    if write and (touched_vins or touched_lids):
        for lid in sorted(touched_lids):
            ldata = lots[lid]
            vin = str(ldata["vin"]).upper()
            reg.save_lot_card(repo_root, ldata, vehicles.get(vin), sibling_lots=lots_by_vin.get(vin, []))
        for vin in sorted(touched_vins | {str(lots[lid]["vin"]).upper() for lid in touched_lids}):
            if vin in vehicles:
                reg.save_vehicle_card(repo_root, vehicles[vin], lots_by_vin.get(vin, []))
        reg.write_board(repo_root, generated_at=now_iso, sync_vehicles=False)

    return {
        "schema_version": 1,
        "status": "ok",
        "observed_at": now_iso,
        "written": bool(write and (touched_vins or touched_lids)),
        "vehicles_updated_count": len(touched_vins),
        "lots_updated_count": len(touched_lids),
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


def cmd_apply(args: argparse.Namespace) -> int:
    repo_root = Path(args.repo_root).resolve()
    obs_paths = [Path(p) for p in args.obs]
    observed_at, obs_rows = load_triage_observations(obs_paths)
    do_write = bool(args.write and not args.dry_run)
    report = apply_triage_observations(repo_root, obs_rows, observed_at=observed_at, write=do_write)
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

    sp_apply = sub.add_parser("apply", help="Apply JSON/TSV passport triage observations to registry/vehicles/ and rebuild BOARD.md.")
    sp_apply.add_argument("--obs", required=True, nargs="+", help="Path(s) to triage observations JSON or TSV")
    sp_apply.add_argument("--write", action="store_true", help="Persist updates to registry/ and BOARD.md")
    sp_apply.add_argument("--dry-run", action="store_true", help="Validate and preview outcomes without writing files")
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
