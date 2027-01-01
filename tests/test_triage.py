"""Unit and integration tests for post-MONITOR passport triage (TRIAGE.md / tools/triage.py)."""

from __future__ import annotations

import json
import re
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "tools"))

import monitor  # noqa: E402
import registry as reg  # noqa: E402
import scoring as sc  # noqa: E402
import triage  # noqa: E402


class TestPassportTriage(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="auctioneer-triage-test-"))
        for sub in ("rules", "searches", "templates"):
            shutil.copytree(REPO_ROOT / sub, self.tmp / sub)
        for sf in (self.tmp / "searches").glob("*.yaml"):
            sf.write_text(
                re.sub(r"(?m)^status:\s+\S+", "status: active", sf.read_text(encoding="utf-8")),
                encoding="utf-8",
                newline="\n",
            )

        # Seed 3 MY2021 VW Tiguan vehicles & lots:
        # 1) pos4=2 (new, unknown trim, mfg=None) -> will be confirmed SE (auto-deactivated!)
        # 2) pos4=2 (new, unknown trim, mfg=None) -> will be confirmed SE R-Line Black (2021, exact D!)
        # 3) pos4=4 (bidding, SEL Premium R-Line, mfg=None) -> will get mfg=2020 warning, decision preserved!
        seed = [
            ("3VV2B7AX9MM033560", "0-46302653", "unknown", None, "new", 39),
            ("3VV2B7AX1MM110678", "1-79503096", "unknown", None, "new", 50),
            ("3VV4B7AX2MM155900", "1-75455756", "SEL Premium R-Line", None, "bidding", 49),
        ]
        for vin, lid, trim, mfg, dec, mk in seed:
            v = {
                "schema_version": 3,
                "entity": "vehicle",
                "vin": vin,
                "line": "vw-tiguan-2021-2021",
                "vehicle": {
                    "make": "Volkswagen",
                    "model": "Tiguan",
                    "year": 2021,
                    "manufacture_year": mfg,
                    "manufacture_date_raw": None,
                    "trim": trim,
                    "engine": "2.0 TSI",
                    "body": "SUV",
                    "drive": "AWD",
                    "confirmed_packages": [],
                    "window_sticker_source": None,
                    "first_seen_at": "2026-12-25T22:48:00Z",
                },
                "provenance": {
                    "trim": {
                        "source": "vin_rules_low" if trim == "unknown" else "vin_rules_high",
                        "actor": "monitor",
                        "lot_id": lid,
                        "verified_at": "2026-12-25T22:48:00Z",
                        "evidence": None,
                    },
                },
                "external_history_rounds": [],
            }
            l = {
                "schema_version": 3,
                "entity": "lot",
                "lot_id": lid,
                "vin": vin,
                "line": "vw-tiguan-2021-2021",
                "platform": "IAAI" if lid.startswith("0-") else "Copart",
                "url": f"https://bid.cars/en/lot/{lid}/2021-Volkswagen-Tiguan-{vin}",
                "first_seen_at": "2026-12-25T22:48:00Z",
                "last_seen_at": "2026-12-25T22:48:00Z",
                "first_snapshot": "snapshots/vw-tiguan-2021-2021/2026-12-25T2248Z.csv",
                "auction_state": "upcoming",
                "decision": dec,
                "decision_reason": None,
                "decision_at": None,
                "v_limit_usd": None,
                "counteroffer_usd": None,
                "listing": {
                    "mileage_k": mk,
                    "mileage_conf": 100,
                    "odometer_status": "Actual",
                    "seller": "State Farm Group Insurance",
                    "seller_approved": True,
                    "seller_status": "insurer",
                    "sale_doc": "Salvage (OH)",
                    "export_ok": True,
                    "location": "Columbus (OH)",
                    "damage": "Front end",
                    "secondary_damage": "None",
                    "secondary_checked": True,
                    "vehicle_status": "Run and Drive",
                    "airbags": "Intact",
                    "keys": "Present",
                    "est_min_usd": 6000,
                    "est_max_usd": 10000,
                    "auction_start_gmt": "2026-12-30 14:30",
                    "current_bid_usd": 0,
                    "buy_now_usd": None,
                    "open_questions": [],
                },
                "media": None,
                "history": None,
                "repair": None,
                "value": None,
            }
            reg.save_vehicle_card(self.tmp, v, [l])
            reg.save_lot_card(self.tmp, l, v, sibling_lots=[l])

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_plan_apply_tsv_auto_deactivates_se_recomputes_d_and_preserves_decision(self) -> None:
        plan = triage.build_triage_plan(self.tmp, search_filter="vw-tiguan-2021-2021")
        self.assertEqual(plan["total_targets"], 3)
        self.assertEqual(plan["need_trim_count"], 2)
        self.assertEqual(plan["need_mfg_year_count"], 3)

        by_id = {t["lot_id"]: t for t in plan["targets"]}
        self.assertEqual(by_id["0-46302653"]["needs"], ["confirm_trim", "confirm_manufacture_year"])
        self.assertEqual(by_id["1-75455756"]["needs"], ["confirm_manufacture_year"])
        self.assertIn("255/40 R20", by_id["0-46302653"]["rule_hint"])

        # Apply via compact TSV (auto-parses 2-digit years from MM/YY!)
        tsv_path = self.tmp / "obs.tsv"
        tsv_path.write_text(
            "# observed_at=2026-12-27T01:00:00Z\n"
            "lot_id\tvin\tconfirmed_trim\tmanufacture_year\tmanufacture_date_raw\tevidence\n"
            "0-46302653\t3VV2B7AX9MM033560\tSE\t\t11/20\t215/65 R17, light headliner\n"
            "1-79503096\t3VV2B7AX1MM110678\tSE R-Line Black\t\t04/21\t255/40 R20, black headliner, R-Line badges\n"
            "1-75455756\t3VV4B7AX2MM155900\t\t2020\t10/20\tB-pillar label 10/20\n",
            encoding="utf-8",
            newline="\n",
        )
        rep_out = self.tmp / "triage_report.json"
        rc = triage.main(["--repo-root", str(self.tmp), "apply", "--obs", str(tsv_path), "--write", "--out", str(rep_out)])
        self.assertEqual(rc, 0)
        rep = json.loads(rep_out.read_text(encoding="utf-8"))
        self.assertEqual(rep["vehicles_updated_count"], 3)
        self.assertEqual(rep["kept_active_count"], 2)
        self.assertEqual(rep["deactivated_count"], 1)

        # Verify SSOT cards (v3: provenance + evidence in vehicle, derived desire/warnings in projections)
        vehicles = reg.load_all_vehicles(self.tmp)
        lots = reg.load_all_lots(self.tmp)
        sc_cfg = reg.load_scoring_config(self.tmp)

        # 1) 0-46302653: SE, decision STILL `new`, provenance preserves evidence, derived desire is None
        self.assertEqual(vehicles["3VV2B7AX9MM033560"]["vehicle"]["trim"], "SE")
        self.assertEqual(vehicles["3VV2B7AX9MM033560"]["vehicle"]["manufacture_year"], 2020)
        self.assertEqual(vehicles["3VV2B7AX9MM033560"]["provenance"]["trim"]["evidence"], "215/65 R17, light headliner")
        self.assertEqual(lots["0-46302653"]["decision"], "new")
        self.assertNotIn("desire", lots["0-46302653"])
        self.assertIsNone(reg.compute_lot_desire(vehicles["3VV2B7AX9MM033560"], lots["0-46302653"], sc_cfg))

        # 2) 1-79503096: SE R-Line Black, 2021, exact derived D, no passport warnings!
        self.assertEqual(vehicles["3VV2B7AX1MM110678"]["vehicle"]["trim"], "SE R-Line Black")
        self.assertEqual(vehicles["3VV2B7AX1MM110678"]["vehicle"]["manufacture_year"], 2021)
        d_795 = reg.compute_lot_desire(vehicles["3VV2B7AX1MM110678"], lots["1-79503096"], sc_cfg)
        self.assertIsNotNone(d_795)
        self.assertFalse(d_795["provisional"])
        self.assertIsNotNone(d_795["d_display"])
        w_795 = reg.collect_lot_warnings(lots["1-79503096"], vehicles["3VV2B7AX1MM110678"])
        self.assertEqual(w_795["passport"], [])
        self.assertEqual(w_795["listing"], [])

        # 3) 1-75455756: bidding preserved, 2020 customs cliff warning derived in passport warnings!
        self.assertEqual(lots["1-75455756"]["decision"], "bidding")
        self.assertEqual(vehicles["3VV4B7AX2MM155900"]["vehicle"]["manufacture_year"], 2020)
        w_754 = reg.collect_lot_warnings(lots["1-75455756"], vehicles["3VV4B7AX2MM155900"])
        self.assertTrue(any("тройной акциз" in q for q in w_754["passport"]))

        # Core criteria evaluation confirms 0-46302653 fails search criteria while 1-79503096 passes,
        # and 1-75455756 exposes the 2020 triple-excise warning in flattened open questions.
        searches = reg.load_searches(self.tmp)
        common_rules = reg.load_yaml_file(self.tmp / "rules" / "common.yaml")
        ok_046, reasons_046 = reg.evaluate_lot_against_search(
            vehicles["3VV2B7AX9MM033560"], lots["0-46302653"], searches["vw-tiguan-2021-2021"], common_rules,
        )
        self.assertFalse(ok_046)
        self.assertTrue(any("SE" in r for r in reasons_046))
        ok_795, reasons_795 = reg.evaluate_lot_against_search(
            vehicles["3VV2B7AX1MM110678"], lots["1-79503096"], searches["vw-tiguan-2021-2021"], common_rules,
        )
        self.assertTrue(ok_795, reasons_795)
        flat_754 = reg.flatten_open_questions(w_754, include_history_and_repair=False)
        self.assertTrue(any("тройной акциз" in q for q in flat_754))

        # Re-running triage plan returns 0 targets!
        plan2 = triage.build_triage_plan(self.tmp, search_filter="vw-tiguan-2021-2021")
        self.assertEqual(plan2["total_targets"], 0)
        self.assertEqual(reg.main(["--repo-root", str(self.tmp), "audit"]), 0)

    def test_monitor_reuses_verified_vehicle_passport_for_relists_and_excludes_se(self) -> None:
        # First confirm 3VV2B7AX9MM033560 as SE and 3VV2B7AX1MM110678 as SE R-Line Black
        triage.apply_triage_observations(
            self.tmp,
            [
                {"lot_id": "0-46302653", "confirmed_trim": "SE", "manufacture_year": 2021, "evidence": "Photo 8: 215/65 R17"},
                {"lot_id": "1-79503096", "confirmed_trim": "SE R-Line Black", "manufacture_year": 2021, "evidence": "Photo 10: 255/40 R20"},
            ],
            write=True,
        )

        # Simulate a future MONITOR run where BOTH VINs appear — including SE relisted under a BRAND NEW lot_id!
        common, scfg, mrules = monitor.load_configs(self.tmp, "vw-tiguan-2021-2021")
        reg_idx = monitor.load_registry_index(self.tmp)
        raw = {
            "status": "ok",
            "observed_at": "2026-12-28T10:00:00Z",
            "lots": [
                # Brand-new lot_id for the ALREADY-CONFIRMED SE VIN -> must be excluded by trim_excluded:SE!
                {
                    "lot_id": "0-99999901", "vin": "3VV2B7AX9MM033560", "year": 2021, "horsepower": 184,
                    "mileage_k": 39, "seller": "Geico", "seller_approved": True,
                    "sale_doc": "Salvage (OH)", "export_ok": True, "damage": "Front end",
                    "secondary_damage": "None", "status": "Run and Drive",
                },
                # Already-confirmed SE R-Line Black VIN -> must pass with exact trim (NOT unknown!)
                {
                    "lot_id": "1-79503096", "vin": "3VV2B7AX1MM110678", "year": 2021, "horsepower": 184,
                    "mileage_k": 50, "seller": "Geico", "seller_approved": True,
                    "sale_doc": "Salvage (OH)", "export_ok": True, "damage": "Front end",
                    "secondary_damage": "None", "status": "Run and Drive",
                },
            ],
        }
        ev = monitor.evaluate_lots(raw, common, scfg, mrules, reg_idx, vpic_mode="off")
        self.assertEqual(ev["excluded_by_reason"].get("trim_excluded:SE"), 1)
        self.assertEqual(ev["passed_count"], 1)
        self.assertEqual(ev["passing"][0]["lot_id"], "1-79503096")
        self.assertEqual(ev["passing"][0]["trim"], "SE R-Line Black")
        self.assertEqual(ev["passing"][0]["_meta"]["decode_source"], "vehicle_passport")
        self.assertEqual(ev["unknown_vin_codes"], [])

    def test_invalid_trim_fails_atomically_without_writing(self) -> None:
        with self.assertRaises(ValueError):
            triage.apply_triage_observations(
                self.tmp,
                [
                    {"lot_id": "0-46302653", "confirmed_trim": "SE", "evidence": "Photo 8: 215/65 R17"},
                    {"lot_id": "1-79503096", "confirmed_trim": "TotallyFakeTrim", "evidence": "Photo 9"},
                ],
                write=True,
            )
        # First valid item must NOT have been written because batch failed atomically
        vehicles = reg.load_all_vehicles(self.tmp)
        self.assertEqual(vehicles["3VV2B7AX9MM033560"]["vehicle"]["trim"], "unknown")

    def test_scoring_obs_supports_confirmed_trim(self) -> None:
        obs_path = self.tmp / "sc_obs.json"
        obs_path.write_text(json.dumps({
            "schema_version": 1,
            "observed_at": "2026-12-27T01:05:00Z",
            "lots": [{"lot_id": "1-79503096", "confirmed_trim": "SE R-Line Black", "manufacture_year": 2021, "evidence": "Photo 10: 255/40 R20, label 04/21"}],
        }), encoding="utf-8")
        rc = sc.main(["--repo-root", str(self.tmp), "desire", "--lots", "1-79503096", "--obs", str(obs_path), "--write"])
        self.assertEqual(rc, 0)
        vehicles = reg.load_all_vehicles(self.tmp)
        lots = reg.load_all_lots(self.tmp)
        self.assertEqual(vehicles["3VV2B7AX1MM110678"]["vehicle"]["trim"], "SE R-Line Black")
        self.assertNotIn("desire", lots["1-79503096"])
        d = reg.compute_lot_desire(vehicles["3VV2B7AX1MM110678"], lots["1-79503096"], reg.load_scoring_config(self.tmp))
        self.assertIsNotNone(d)
        self.assertFalse(d["provisional"])

    def test_t1_and_t4_monitor_after_triage_preserves_passport_evidence_excise_and_derived_desire(self) -> None:
        # 1) Triage confirms 1-79503096 as SE R-Line Black, manufacture_year=2020 (10/20) with evidence,
        #    and 0-46302653 as non-target SE (derived D = None).
        triage.apply_triage_observations(
            self.tmp,
            [
                {"lot_id": "1-79503096", "confirmed_trim": "SE R-Line Black", "manufacture_year": 2020, "manufacture_date_raw": "10/20", "evidence": "Photo 9: 255/40 R20, label 10/20"},
                {"lot_id": "0-46302653", "confirmed_trim": "SE", "manufacture_year": 2021, "manufacture_date_raw": "03/21", "evidence": "Photo 7: 215/65 R17, label 03/21"},
            ],
            write=True,
        )

        # 2) Run a subsequent full MONITOR build + publish on 1-79503096 (pos4=2 ambiguous VIN!)
        raw_p = self.tmp / "raw_after_triage.json"
        raw_p.write_text(json.dumps({
            "schema_version": 1, "status": "ok", "search_url": "x",
            "observed_at": "2026-12-28T10:00:00Z", "counter_after": 1,
            "lots": [{
                "lot_id": "1-79503096", "vin": "3VV2B7AX1MM110678", "year": 2021, "horsepower": 184,
                "mileage_k": 50, "seller": "State Farm Group Insurance", "seller_approved": True,
                "sale_doc": "Salvage (OH)", "export_ok": True, "location": "Columbus (OH)",
                "damage": "Front end", "secondary_damage": "None", "status": "Run and Drive",
                "auction_start_gmt": "2026-12-30 14:30", "current_bid_usd": 1200, "sale_status": "upcoming",
            }],
        }), encoding="utf-8")
        rep_p = self.tmp / "build_after_triage.json"
        self.assertEqual(monitor.main(["--repo-root", str(self.tmp), "build", "--search", "vw-tiguan-2021-2021", "--raw", str(raw_p), "--out", str(rep_p)]), 0)
        self.assertEqual(monitor.main(["--repo-root", str(self.tmp), "publish", "--report", str(rep_p)]), 0)

        # Passport + provenance + evidence MUST survive MONITOR untouched!
        v = reg.load_all_vehicles(self.tmp)["3VV2B7AX1MM110678"]
        self.assertEqual(v["vehicle"]["trim"], "SE R-Line Black")
        self.assertEqual(v["vehicle"]["manufacture_year"], 2020)
        self.assertEqual(v["provenance"]["trim"]["evidence"], "Photo 9: 255/40 R20, label 10/20")
        self.assertEqual(v["provenance"]["manufacture_year"]["evidence"], "Photo 9: 255/40 R20, label 10/20")

        # +~$2 300 excise warning MUST survive MONITOR in card MD and core warnings (without creating BOARD.md)!
        lot_md_1 = (self.tmp / "registry" / "lots" / "vw-tiguan-2021-2021" / "1-79503096.md").read_text(encoding="utf-8")
        self.assertIn("+~$2 300", lot_md_1)
        self.assertNotIn("trim: unknown", lot_md_1)
        self.assertFalse((self.tmp / "BOARD.md").exists())
        all_lots = reg.load_all_lots(self.tmp)
        all_vehs = reg.load_all_vehicles(self.tmp)
        sc_cfg = reg.load_scoring_config(self.tmp)
        w_795 = reg.collect_lot_warnings(all_lots["1-79503096"], all_vehs["3VV2B7AX1MM110678"], sc_cfg)
        self.assertTrue(any("+~$2 300" in w for w in w_795["passport"]))
        self.assertTrue(any("+~$2 300" in q for q in reg.flatten_open_questions(w_795, include_history_and_repair=False)))
        # T4: desire omitted from YAML, exact for SE R-Line Black, None for confirmed SE, zero diff on repeat publish!
        for lobj in all_lots.values():
            self.assertNotIn("desire", lobj)
        self.assertIsNone(reg.compute_lot_desire(all_vehs["3VV2B7AX9MM033560"], all_lots["0-46302653"], sc_cfg))
        d_795 = reg.compute_lot_desire(all_vehs["3VV2B7AX1MM110678"], all_lots["1-79503096"], sc_cfg)
        self.assertIsNotNone(d_795)
        self.assertFalse(d_795["provisional"])

        # Repeat publish with identical observation -> zero diff on card Markdown!
        self.assertEqual(monitor.main(["--repo-root", str(self.tmp), "publish", "--report", str(rep_p)]), 0)
        lot_md_2 = (self.tmp / "registry" / "lots" / "vw-tiguan-2021-2021" / "1-79503096.md").read_text(encoding="utf-8")
        self.assertEqual(lot_md_1, lot_md_2)
        self.assertEqual(reg.main(["--repo-root", str(self.tmp), "audit"]), 0)

    def test_fetch_triage_photos_vinscan_fallback_bid_rider_and_missing(self) -> None:
        jpg_bytes = b"\xff\xd8\xff\xe0" + b"\x00" * 32
        webp_bytes = b"RIFF\x1a\x00\x00\x00WEBPVP8L\x0e\x00\x00\x00" + b"\x00" * 12

        vs_html_ok = """<!doctype html><html><head>
        <meta name="description" content="2021 VW Tiguan, VIN 3VV2B7AX9MM033560: IAAI ლოტი 46302653">
        </head><body>
        <img src="/api/img/tiguan-3vv2b7ax9mm033560-1.webp?src=https%3A%2F%2Fvis.iaai.com%2Fdeepzoom%3FimageKey%3D100~I1&amp;w=264">
        <img src="/api/img/tiguan-3vv2b7ax9mm033560-2.webp?src=https%3A%2F%2Fvis.iaai.com%2Fdeepzoom%3FimageKey%3D100~I2&amp;w=264">
        </body></html>"""
        br_html_ok = """<!doctype html><html><body>
        <img src="https://i1.carstat.dev/copart/volkswagen/tiguan/2021/79503096/3VV2B7AX1MM110678-1-abc.webp">
        <img src="https://i1.carstat.dev/copart/volkswagen/tiguan/2021/79503096/3VV2B7AX1MM110678-2-def.webp">
        </body></html>"""

        def fake_vs(vin: str) -> tuple[int, str]:
            if vin == "3VV2B7AX9MM033560":
                return (200, vs_html_ok)
            return (404, "not found")

        def fake_br(vin: str) -> tuple[int, str]:
            if vin == "3VV2B7AX1MM110678":
                return (200, br_html_ok)
            return (404, "not found")

        def fake_bytes(url: str) -> bytes:
            # First IAAI upstream returns HTML soft-error -> must automatically fall back to vinscan /api/img!
            if url.startswith("https://vis.iaai.com/") and "100~I1" in url:
                return b"<html>blocked</html>"
            if url.startswith("https://vinscan.ge/api/img") or "carstat.dev" in url:
                return webp_bytes
            return jpg_bytes

        plan = triage.build_triage_plan(self.tmp)
        photos_dir = self.tmp / "scratch_photos"
        manifest = triage.fetch_triage_photos(
            plan["targets"],
            out_dir=photos_dir,
            max_photos=10,
            delay_sec=0.0,
            vinscan_fetcher=fake_vs,
            bid_rider_fetcher=fake_br,
            bytes_fetcher=fake_bytes,
        )
        self.assertEqual(manifest["total_lots"], 3)
        self.assertEqual(manifest["ok_count"], 2)
        self.assertEqual(manifest["missing_count"], 1)

        by_id = {x["lot_id"]: x for x in manifest["lots"]}
        self.assertEqual(by_id["0-46302653"]["status"], "ok")
        self.assertEqual(by_id["0-46302653"]["source"], "vinscan")
        self.assertEqual(by_id["0-46302653"]["downloaded_count"], 2)
        self.assertTrue(by_id["0-46302653"]["files"][0].endswith("01.webp"))
        self.assertTrue(by_id["0-46302653"]["files"][1].endswith("02.jpg"))
        for fp in by_id["0-46302653"]["files"]:
            self.assertTrue(Path(fp).is_file())

        self.assertEqual(by_id["1-79503096"]["status"], "ok")
        self.assertEqual(by_id["1-79503096"]["source"], "bid_rider")
        self.assertEqual(by_id["1-79503096"]["downloaded_count"], 2)

        self.assertEqual(by_id["1-75455756"]["status"], "no_photos")
        self.assertEqual(by_id["1-75455756"]["files"], [])

    def test_plan_skips_delisted_and_apply_integrates_with_git_sync(self) -> None:
        import subprocess
        import git_sync  # noqa: WPS433

        # Mark 0-46302653 as delisted -> plan MUST skip it as FINAL_AUCTION_STATES
        self.assertEqual(
            reg.main(["--repo-root", str(self.tmp), "decide", "--lot", "0-46302653", "--auction-state", "delisted"]),
            0,
        )
        plan = triage.build_triage_plan(self.tmp, search_filter="vw-tiguan-2021-2021")
        self.assertNotIn("0-46302653", [t["lot_id"] for t in plan["targets"]])

        # Dry-run apply returns empty modified_files and no `committed` key
        scratch = Path(tempfile.mkdtemp(prefix="auctioneer-triage-scratch-"))
        origin = Path(tempfile.mkdtemp(prefix="auctioneer-triage-origin-"))
        self.addCleanup(lambda: shutil.rmtree(scratch, ignore_errors=True))
        self.addCleanup(lambda: shutil.rmtree(origin, ignore_errors=True))

        obs_p = scratch / "obs.json"
        obs_p.write_text(json.dumps({
            "observed_at": "2026-12-29T10:00:00Z",
            "lots": [{"lot_id": "1-79503096", "confirmed_trim": "SE R-Line Black", "manufacture_year": 2021, "manufacture_date_raw": "04/21", "evidence": "Photo 10: 255/40 R20, 04/21"}],
        }), encoding="utf-8")
        dry_rep = scratch / "triage_dry.json"
        self.assertEqual(triage.main(["--repo-root", str(self.tmp), "apply", "--obs", str(obs_p), "--dry-run", "--out", str(dry_rep)]), 0)
        dry_data = json.loads(dry_rep.read_text(encoding="utf-8"))
        self.assertEqual(dry_data["modified_files"], [])
        self.assertNotIn("committed", dry_data)

        # Init git repo + origin and verify --write --out -> git_sync publish --from-report
        def _git(cwd: Path, *args: str) -> str:
            return subprocess.run(["git", *args], cwd=str(cwd), text=True, capture_output=True, check=True).stdout.strip()

        (self.tmp / ".github").mkdir(parents=True, exist_ok=True)
        shutil.copy2(REPO_ROOT / ".github" / "ownership.json", self.tmp / ".github" / "ownership.json")
        _git(origin, "init", "--bare", "-b", "main")
        _git(self.tmp, "init", "-b", "main")
        _git(self.tmp, "config", "user.name", "Triage Bot")
        _git(self.tmp, "config", "user.email", "triage@example.com")
        _git(self.tmp, "remote", "add", "origin", str(origin))
        _git(self.tmp, "add", ".")
        _git(self.tmp, "commit", "-m", "Seed")
        _git(self.tmp, "push", "-u", "origin", "main")

        pub_rep = scratch / "triage_apply.json"
        self.assertEqual(
            triage.main(["--repo-root", str(self.tmp), "apply", "--obs", str(obs_p), "--write", "--out", str(pub_rep)]),
            0,
        )
        rep_data = json.loads(pub_rep.read_text(encoding="utf-8"))
        self.assertNotIn("committed", rep_data)
        self.assertIn("registry/vehicles/vw-tiguan-2021-2021/3VV2B7AX1MM110678.md", rep_data["modified_files"])
        self.assertIn("registry/lots/vw-tiguan-2021-2021/1-79503096.md", rep_data["modified_files"])
        self.assertTrue(rep_data["commit_subject"].startswith("Passport triage: 1 vehicles"))
        self.assertEqual(git_sync.main(["publish", "--zone", "core", "--repo-root", str(self.tmp), "--from-report", str(pub_rep)]), 0)
        self.assertEqual(_git(self.tmp, "status", "--porcelain"), "")
        committed = sorted(_git(self.tmp, "diff-tree", "--no-commit-id", "--name-only", "-r", "HEAD").splitlines())
        self.assertEqual(committed, sorted(rep_data["modified_files"]))

    def test_mazda3_carbon_edition_triage_matrix_and_preferred_confirmation(self) -> None:
        # Seed all 10 pos7=L (year, drive) combinations across MY2021-2024:
        # Must enter TRIAGE targets: ALL 2022, ALM 2023, BLM 2023, BLM 2024
        # Must NOT enter TRIAGE targets (for trim): BLL 2022, ALM 2024, and ALL 2021 codes (ALL/ALM/BLL/BLM)
        m3_seed = [
            # (vin, lot_id, year, drive, prov_source, mfg_year)
            ("JM1BPALL0M1308561", "0-51000001", 2021, "FWD", "vin_rules_high", 2021),
            ("JM1BPALM0M1308562", "0-51000002", 2021, "FWD", "vin_rules_high", 2021),
            ("JM1BPBLL0M1402137", "0-51000003", 2021, "AWD", "vin_rules_high", 2021),
            ("JM1BPBLM0M1402138", "0-51000004", 2021, "AWD", "vin_rules_high", 2021),
            ("JM1BPALL4N1516508", "0-51000005", 2022, "FWD", "vin_rules_medium", None),  # target!
            ("JM1BPBLL6N1515737", "0-51000006", 2022, "AWD", "vin_rules_high", None),    # NOT target
            ("JM1BPALM7P1613987", "0-51000007", 2023, "FWD", "vin_rules_medium", None),  # target!
            ("JM1BPBLM0P1613988", "0-51000008", 2023, "AWD", "vin_rules_medium", None),  # target!
            ("JM1BPALMXR1714377", "0-51000009", 2024, "FWD", "vin_rules_high", None),    # NOT target
            ("JM1BPBLM8R1658476", "0-51000010", 2024, "AWD", "vin_rules_medium", None),  # target!
        ]
        scoring_cfg = sc.load_scoring_config(self.tmp)
        for vin, lid, yr, drv, prov_src, mfg in m3_seed:
            v = reg.create_vehicle(
                vin,
                "mazda-3-2021-2024",
                make="Mazda",
                model="3",
                year=yr,
                trim="Preferred",
                engine="2.5 NA",
                body="Hatchback",
                drive=drv,
                observed_at="2027-01-01T20:33:18Z",
                source=prov_src,
                actor="monitor",
                lot_id=lid,
            )
            if mfg is not None:
                v["vehicle"]["manufacture_year"] = mfg
                v["provenance"]["manufacture_year"] = {
                    "source": "door_sticker",
                    "actor": "triage",
                    "lot_id": lid,
                    "verified_at": "2027-01-01T20:35:00Z",
                    "evidence": "Door sticker 05/21",
                }
            l = {
                "schema_version": 3,
                "entity": "lot",
                "lot_id": lid,
                "vin": vin,
                "line": "mazda-3-2021-2024",
                "platform": "IAAI",
                "url": f"https://bid.cars/en/lot/{lid}/{yr}-Mazda-3-{vin}",
                "first_seen_at": "2027-01-01T20:33:18Z",
                "last_seen_at": "2027-01-01T20:33:18Z",
                "first_snapshot": "snapshots/mazda-3-2021-2024/2027-01-01T2033Z.csv",
                "auction_state": "upcoming",
                "decision": "new",
                "decision_reason": None,
                "decision_at": None,
                "v_limit_usd": None,
                "counteroffer_usd": None,
                "listing": {
                    "mileage_k": 30,
                    "mileage_conf": 100,
                    "odometer_status": "Actual",
                    "seller": "Progressive Casualty Insurance",
                    "seller_approved": True,
                    "seller_status": "insurer",
                    "sale_doc": "Salvage (OH)",
                    "export_ok": True,
                    "location": "Columbus (OH)",
                    "damage": "Collision | Rear",
                    "secondary_damage": "None",
                    "secondary_checked": True,
                    "vehicle_status": "Run and Drive",
                    "airbags": "Intact",
                    "keys": "Present",
                    "est_min_usd": 3000,
                    "est_max_usd": 6000,
                    "auction_start_gmt": "2027-01-06 14:30",
                    "current_bid_usd": 0,
                    "buy_now_usd": None,
                    "open_questions": [],
                },
                "media": None,
                "history": None,
                "repair": None,
                "value": None,
            }
            reg.save_vehicle_card(self.tmp, v, [l], scoring_cfg=scoring_cfg)
            reg.save_lot_card(self.tmp, l, v, scoring_cfg=scoring_cfg)

        plan = triage.build_triage_plan(self.tmp, search_filter="mazda-3-2021-2024")
        target_ids = [t["lot_id"] for t in plan["targets"]]
        self.assertEqual(
            target_ids,
            ["0-51000005", "0-51000007", "0-51000008", "0-51000010"],
        )
        for t in plan["targets"]:
            self.assertEqual(t["needs"], ["confirm_trim"])
            self.assertEqual(t["current_trim"], "Preferred")
            self.assertEqual(t["possible_trims"], ["Preferred", "Carbon Edition"])
            self.assertIn("красная кожа", t["rule_hint"])

        # Also check trim_only=True when a 2021 lot has manufacture_year=None -> STILL never enters trim targets
        v21 = reg.load_all_vehicles(self.tmp)["JM1BPALL0M1308561"]
        v21["vehicle"]["manufacture_year"] = None
        v21["provenance"].pop("manufacture_year", None)
        reg.save_vehicle_card(self.tmp, v21, [reg.load_all_lots(self.tmp)["0-51000001"]], scoring_cfg=scoring_cfg)
        plan_trim_only = triage.build_triage_plan(self.tmp, search_filter="mazda-3-2021-2024", trim_only=True)
        self.assertEqual([t["lot_id"] for t in plan_trim_only["targets"]], ["0-51000005", "0-51000007", "0-51000008", "0-51000010"])

        # Confirm Carbon Edition on ALM 2023 AND confirm Preferred on BLM 2024 -> BOTH must leave targets!
        rep = triage.apply_triage_observations(
            self.tmp,
            [
                {
                    "lot_id": "0-51000007",
                    "confirmed_trim": "Carbon Edition",
                    "evidence": "Photo 8: red leather interior",
                },
                {
                    "lot_id": "0-51000010",
                    "confirmed_trim": "Preferred",
                    "evidence": "Photo 8: black leatherette interior",
                },
            ],
            observed_at="2027-01-01T21:15:00Z",
            write=True,
        )
        self.assertEqual(rep["vehicles_updated_count"], 2)
        vehs_after = reg.load_all_vehicles(self.tmp)
        self.assertEqual(vehs_after["JM1BPALM7P1613987"]["vehicle"]["trim"], "Carbon Edition")
        self.assertEqual(vehs_after["JM1BPALM7P1613987"]["provenance"]["trim"]["source"], "triage_visual")
        self.assertEqual(vehs_after["JM1BPBLM8R1658476"]["vehicle"]["trim"], "Preferred")
        self.assertEqual(vehs_after["JM1BPBLM8R1658476"]["provenance"]["trim"]["source"], "triage_visual")

        plan_after = triage.build_triage_plan(self.tmp, search_filter="mazda-3-2021-2024", trim_only=True)
        self.assertEqual([t["lot_id"] for t in plan_after["targets"]], ["0-51000005", "0-51000008"])


if __name__ == "__main__":
    unittest.main()
