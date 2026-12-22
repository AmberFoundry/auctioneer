"""Unit and integration tests for Auctioneer's agent-first monitoring toolkit."""

from __future__ import annotations

import csv
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "tools"))

import mini_yaml  # noqa: E402
import monitor  # noqa: E402


class TestMiniYaml(unittest.TestCase):
    def test_parses_all_repo_yaml_files(self) -> None:
        for path in sorted(list((REPO_ROOT / "rules").glob("*.yaml")) + list((REPO_ROOT / "searches").glob("*.yaml"))):
            data = mini_yaml.load_yaml_file(path)
            self.assertIsInstance(data, dict, f"Failed dict root on {path}")
            self.assertTrue(len(data) > 0, f"Empty parse on {path}")

    def test_urls_inline_lists_quotes_and_comments(self) -> None:
        sample = """
# Top comment
site:
  url: https://bid.cars/en/search/results?make=Audi&year-from=2021 # trailing comment
  year: [2021, 2024]
vin_map:
  "0":
    trim: S
    confidence: high
power_hp_to_engine:
  184: 40 TFSI
patterns:
  - "(?i)\\\\bjunk\\\\b"
"""
        parsed = mini_yaml.load_yaml_text(sample)
        self.assertEqual(
            parsed["site"]["url"],
            "https://bid.cars/en/search/results?make=Audi&year-from=2021",
        )
        self.assertEqual(parsed["site"]["year"], [2021, 2024])
        self.assertEqual(parsed["vin_map"]["0"]["trim"], "S")
        self.assertEqual(parsed["power_hp_to_engine"][184], "40 TFSI")
        self.assertEqual(parsed["patterns"][0], r"(?i)\bjunk\b")


class TestDomainRules(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.common, cls.q5_search, cls.q5_rules = monitor.load_configs(REPO_ROOT, "audi-q5-2021-2024")
        _, cls.q3_search, cls.q3_rules = monitor.load_configs(REPO_ROOT, "audi-q3-2021-2024")
        _, cls.tig_search, cls.tig_rules = monitor.load_configs(REPO_ROOT, "vw-tiguan-2022-2024")

    def test_mileage_confidence_table_from_common_md(self) -> None:
        params = self.q5_search["mileage_confidence"]
        expected = {
            0: 100,
            50: 100,
            55: 99,
            60: 92,
            62: 82,
            64: 62,
            65: 50,
            66: 37,
            68: 18,
            70: 7,
            72: 2,
            75: 0,
            80: 0,
        }
        for v, exp in expected.items():
            self.assertEqual(monitor.compute_mileage_conf(v, params), exp, f"mileage {v}k")

    def test_mileage_confidence_matches_all_historical_snapshots(self) -> None:
        for csv_path in sorted((REPO_ROOT / "snapshots").glob("*/*.csv")):
            search_id = csv_path.parent.name
            _, scfg, _ = monitor.load_configs(REPO_ROOT, search_id)
            with csv_path.open("r", encoding="utf-8", newline="") as f:
                for row in csv.DictReader(f):
                    got = monitor.compute_mileage_conf(int(row["mileage_k"]), scfg["mileage_confidence"])
                    self.assertEqual(got, int(row["mileage_conf"]), f"{csv_path.name} {row['lot_id']}")

    def test_vin_decoding_q5_q3_tiguan_and_power_mismatch(self) -> None:
        # Q5 Premium Plus 45 TFSI 2024
        d = monitor.decode_vin("WA1EAAFY0R2054190", self.q5_rules, horsepower=261)
        self.assertTrue(d["valid"])
        self.assertEqual(d["formatted_trim"], "Premium Plus 45 TFSI")
        self.assertFalse(d["unknown_vin"])
        self.assertFalse(d["vin_power_mismatch"])

        # Q5 VIN vs HP mismatch
        d_mis = monitor.decode_vin("WA1EAAFY0R2054190", self.q5_rules, horsepower=201)
        self.assertTrue(d_mis["vin_power_mismatch"])

        # Q5 low-confidence code BB -> unknown_vin
        d_low = monitor.decode_vin("WA1BBAFY0R2000001", self.q5_rules, horsepower=201)
        self.assertTrue(d_low["unknown_vin"])
        self.assertEqual(d_low["formatted_trim"], "unknown")

        # Q5 Sportback 5A -> excluded by body filter
        d_sb = monitor.decode_vin("WA15AAFY0R2000002", self.q5_rules, horsepower=261)
        self.assertEqual(d_sb["body"], "Sportback")
        self.assertEqual(monitor.check_search_vehicle_filters(d_sb, self.q5_search, 2024, 15), "body_excluded:Sportback")

        # Q5 Hybrid F2 -> excluded by engine filter
        d_hyb = monitor.decode_vin("WA1F2AFY0R2000003", self.q5_rules, horsepower=362)
        self.assertEqual(
            monitor.check_search_vehicle_filters(d_hyb, self.q5_search, 2024, 15),
            "engine_excluded:55 TFSI e",
        )

        # Q3 Premium 45 TFSI
        d_q3 = monitor.decode_vin("WA1DECF32R1157505", self.q3_rules, horsepower=228)
        self.assertEqual(d_q3["formatted_trim"], "Premium 45 TFSI")

        # Tiguan SE R-Line Black AWD (`8`) vs SE FWD (`3`)
        d_tig_ok = monitor.decode_vin("3VV8B7AX0RM227198", self.tig_rules, horsepower=184)
        self.assertEqual(d_tig_ok["formatted_trim"], "SE R-Line Black")
        self.assertIsNone(monitor.check_search_vehicle_filters(d_tig_ok, self.tig_search, 2024, 14))

        d_tig_fwd = monitor.decode_vin("3VV3B7AX0PM000001", self.tig_rules, horsepower=184)
        self.assertEqual(monitor.check_search_vehicle_filters(d_tig_fwd, self.tig_search, 2023, 20), "drive_excluded:FWD")

        # Unseen VIN code -> kept with trim: unknown (not silently dropped!)
        d_unk = monitor.decode_vin("WA1ZZCF32R1157505", self.q3_rules, horsepower=228)
        self.assertTrue(d_unk["unknown_vin"])
        self.assertEqual(d_unk["formatted_trim"], "unknown")
        self.assertIsNone(monitor.check_search_vehicle_filters(d_unk, self.q3_search, 2024, 15))

    def test_sale_doc_and_seller_matrix(self) -> None:
        self.assertEqual(monitor.classify_sale_doc("Salvage (OH)", self.common), "salvage")
        self.assertEqual(monitor.classify_sale_doc("MV-907A (NY)", self.common), "salvage")
        self.assertEqual(monitor.classify_sale_doc("Rebuildable (FL)", self.common), "salvage")
        self.assertEqual(monitor.classify_sale_doc("SC (NC)", self.common), "salvage")
        self.assertEqual(monitor.classify_sale_doc("Clear claim paid (WI)", self.common), "clean")
        self.assertEqual(monitor.classify_sale_doc("Original (TX)", self.common), "clean")
        self.assertEqual(monitor.classify_sale_doc("Junk bill of sale (CA)", self.common), "parts_only")
        self.assertEqual(monitor.classify_sale_doc("Nonrepairable (TX)", self.common), "parts_only")
        self.assertEqual(monitor.classify_sale_doc("SM (NY)", self.common), "unverified")
        self.assertEqual(monitor.classify_sale_doc("BS (WA)", self.common), "unverified")

        # Insurer + clean -> check_doc
        ev = monitor.evaluate_seller("Progressive Casualty Insurance", True, "clean", self.common)
        self.assertEqual(ev["decision"], "keep")
        self.assertEqual(ev["seller_status"], "insurer")
        self.assertIn("check_doc", ev["flags"])

        # No information + approved + salvage -> likely_insurance
        ev2 = monitor.evaluate_seller("No information", True, "salvage", self.common)
        self.assertEqual(ev2["decision"], "keep")
        self.assertEqual(ev2["seller_status"], "likely_insurance")

        # No information + approved + clean -> excluded
        ev3 = monitor.evaluate_seller("No information", True, "clean", self.common)
        self.assertEqual(ev3["decision"], "exclude")

        # Non-approved -> excluded
        ev4 = monitor.evaluate_seller("Progressive Casualty Insurance", False, "salvage", self.common)
        self.assertEqual(ev4["decision"], "exclude")

        # Dealer keyword -> excluded
        ev5 = monitor.evaluate_seller("ABC Motors Auto Sales", True, "salvage", self.common)
        self.assertEqual(ev5["decision"], "exclude")

        # Missing in listing (`---`) -> needs_detail
        ev6 = monitor.evaluate_seller("---", None, "salvage", self.common)
        self.assertEqual(ev6["decision"], "needs_detail")

    def test_damage_exclusions_primary_and_secondary(self) -> None:
        self.assertEqual(
            monitor.check_damage_exclusions("Collision", "Front end", "Water/Flood", self.common, self.q5_search)[0],
            True,
        )
        self.assertEqual(
            monitor.check_damage_exclusions("Rollover", "Front end", None, self.common, self.q5_search)[0],
            True,
        )
        self.assertEqual(
            monitor.check_damage_exclusions("Collision", "Front end", "Rear", self.common, self.q5_search)[0],
            False,
        )


class TestEndToEndPipeline(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="auctioneer-test-"))
        for sub in ("rules", "searches", "templates"):
            shutil.copytree(REPO_ROOT / sub, self.tmp / sub)
        (self.tmp / "snapshots" / "audi-q5-2021-2024").mkdir(parents=True)
        # Seed a previous snapshot with 2 lots (one will disappear, one will change Buy Now/date)
        prev_csv = self.tmp / "snapshots" / "audi-q5-2021-2024" / "2026-12-22T0706Z.csv"
        prev_csv.write_text(
            "lot_id,auction,year,trim,vin,mileage_k,mileage_conf,seller,seller_status,sale_doc,export_ok,location,damage,status,est_min_usd,est_max_usd,auction_start_gmt,current_bid_usd,buy_now_usd,url\n"
            "0-46616776,IAAI,2024,Premium Plus 45 TFSI,WA1EAAFY0R2054190,15,100,Arbella Insurance Company,insurer,Salvage (MA),yes,Boston South (MA),Collision | Left front,Run and Drive,12740,19430,2026-12-23 14:30,0,,https://bid.cars/en/lot/0-46616776/2024-Audi-Q5-WA1EAAFY0R2054190\n"
            "0-46473155,IAAI,2021,Premium Plus 45 TFSI,WA1BAAFY6M2096293,35,100,State Farm Group Insurance,insurer,Salvage (MO),yes,St. Louis (IL),Collision | Right front,Run and Drive,10350,14160,2026-12-22 15:30,3650,,https://bid.cars/en/lot/0-46473155/2021-Audi-Q5-WA1BAAFY6M2096293\n",
            encoding="utf-8",
        )
        # Seed known index:
        # - 0-46616776 is OPEN
        # - 1-70783406 (VIN WA1GAAFY1R2000111) was CLOSED (rejected) -> relist under 1-99999999 must NOT open PR!
        self.known_path = self.tmp / "known.json"
        self.known_path.write_text(
            json.dumps(
                {
                    "lots": {
                        "0-46616776": {"lot_id": "0-46616776", "state": "OPEN", "pr_number": 31, "vin": "WA1EAAFY0R2054190"},
                        "1-70783406": {"lot_id": "1-70783406", "state": "CLOSED", "pr_number": 40, "vin": "WA1GAAFY1R2000111"},
                    },
                    "vins": {
                        "WA1EAAFY0R2054190": [{"lot_id": "0-46616776", "state": "OPEN", "pr_number": 31, "vin": "WA1EAAFY0R2054190"}],
                        "WA1GAAFY1R2000111": [{"lot_id": "1-70783406", "state": "CLOSED", "pr_number": 40, "vin": "WA1GAAFY1R2000111"}],
                    },
                }
            ),
            encoding="utf-8",
        )

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_exit_codes_blocked_incomplete_layout(self) -> None:
        for status, exp_code in [("blocked", 3), ("incomplete", 2), ("layout_error", 4)]:
            p = self.tmp / f"raw_{status}.json"
            p.write_text(json.dumps({"schema_version": 1, "status": status, "search_url": "x", "observed_at": "2026-12-22T22:00:00Z", "lots": []}), encoding="utf-8")
            rc = monitor.main(["--repo-root", str(self.tmp), "plan", "--search", "audi-q5-2021-2024", "--raw", str(p), "--offline", "--known-index", str(self.known_path)])
            self.assertEqual(rc, exp_code)

    def test_two_phase_plan_build_cache_vin_dedup_and_dry_run_publish(self) -> None:
        raw_path = self.tmp / "raw.json"
        raw_payload = {
            "schema_version": 1,
            "status": "ok",
            "calibrated": True,
            "search_url": "https://bid.cars/...",
            "observed_at": "2026-12-22T22:00:00Z",
            "counter_before": 5,
            "counter_after": 5,
            "lots": [
                # 1) Existing OPEN lot with rescheduled date & new Buy Now (already has insurer -> no detail needed)
                {
                    "lot_id": "0-46616776",
                    "vin": "WA1EAAFY0R2054190",
                    "year": 2024,
                    "horsepower": 261,
                    "odometer_mi": 15200,
                    "seller": "Arbella Insurance Company",
                    "seller_approved": True,
                    "sale_doc": "Salvage (MA)",
                    "export_ok": True,
                    "location": "Boston South (MA)",
                    "loss_type": "Collision",
                    "damage": "Left front",
                    "status": "Run and Drive",
                    "est_min_usd": 12740,
                    "est_max_usd": 19430,
                    "auction_start_gmt": "2026-12-29 14:30",
                    "current_bid_usd": 1500,
                    "buy_now_usd": 16500,
                    "sale_status": "upcoming",
                },
                # 2) Relist of previously CLOSED/rejected VIN under a NEW lot_id -> must NOT request detail or open PR!
                {
                    "lot_id": "1-99999999",
                    "vin": "WA1GAAFY1R2000111",
                    "year": 2024,
                    "horsepower": 261,
                    "mileage_k": 16,
                    "seller": "---",
                    "seller_approved": None,
                    "sale_doc": "Salvage (OH)",
                    "export_ok": True,
                    "location": "Cleveland (OH)",
                    "damage": "Front end",
                    "status": "Run and Drive",
                    "auction_start_gmt": "2026-12-28 15:00",
                    "current_bid_usd": 0,
                    "sale_status": "upcoming",
                },
                # 3) Brand-new lot with seller: --- -> phase 1 requests detail; detail confirms insurer + clean secondary damage
                {
                    "lot_id": "1-88888888",
                    "vin": "WA1GAAFY2R2000222",
                    "year": 2024,
                    "horsepower": 261,
                    "odometer_mi": 24600,
                    "seller": "---",
                    "seller_approved": None,
                    "sale_doc": "SC (NC)",
                    "export_ok": True,
                    "location": "Raleigh (NC)",
                    "damage": "Front end",
                    "status": "Run and Drive",
                    "est_min_usd": 12000,
                    "est_max_usd": 18000,
                    "auction_start_gmt": "2026-12-22 15:00",
                    "current_bid_usd": 4500,
                    "sale_status": "live",
                },
                # 4) Brand-new lot with seller: --- -> detail reveals HIDDEN Secondary Damage: Flood -> EXCLUDED!
                {
                    "lot_id": "1-77777777",
                    "vin": "WA1EAAFY3R2000333",
                    "year": 2024,
                    "horsepower": 261,
                    "mileage_k": 18,
                    "seller": "---",
                    "seller_approved": None,
                    "sale_doc": "Salvage (FL)",
                    "export_ok": True,
                    "location": "Miami (FL)",
                    "damage": "Front end",
                    "status": "Run and Drive",
                    "auction_start_gmt": "2026-12-28 15:00",
                    "current_bid_usd": 0,
                    "sale_status": "upcoming",
                },
                # 5) Brand-new lot with seller: --- -> detail reveals dealer (not approved) -> EXCLUDED and cached as non_insurer!
                {
                    "lot_id": "1-66666666",
                    "vin": "WA1EAAFY4R2000444",
                    "year": 2024,
                    "horsepower": 261,
                    "mileage_k": 20,
                    "seller": "---",
                    "seller_approved": None,
                    "sale_doc": "Salvage (TX)",
                    "export_ok": True,
                    "location": "Dallas (TX)",
                    "damage": "Rear",
                    "status": "Run and Drive",
                    "auction_start_gmt": "2026-12-28 15:00",
                    "current_bid_usd": 0,
                    "sale_status": "upcoming",
                },
            ],
        }
        raw_path.write_text(json.dumps(raw_payload), encoding="utf-8")

        # Step A: plan
        plan_out = self.tmp / "plan.json"
        rc = monitor.main(["--repo-root", str(self.tmp), "plan", "--search", "audi-q5-2021-2024", "--raw", str(raw_path), "--out", str(plan_out), "--offline", "--known-index", str(self.known_path)])
        self.assertEqual(rc, 0)
        plan = json.loads(plan_out.read_text(encoding="utf-8"))
        detail_ids = [d["lot_id"] for d in plan["detail_urls"]]
        # Existing 0-46616776 and rejected relist 1-99999999 must NOT be requested!
        self.assertEqual(detail_ids, ["1-66666666", "1-77777777", "1-88888888"])
        self.assertEqual(len(plan["relisted_rejected_vins"]), 1)
        self.assertEqual(plan["relisted_rejected_vins"][0]["lot_id"], "1-99999999")

        # Step B: build with details
        details_path = self.tmp / "details.json"
        details_path.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "observed_at": "2026-12-22T22:02:00Z",
                    "lots": [
                        {
                            "lot_id": "1-88888888",
                            "status": "ok",
                            "vin": "WA1GAAFY2R2000222",
                            "seller": "Insurance Company",
                            "seller_approved": True,
                            "sale_doc": "SC (NC)",
                            "export_ok": True,
                            "primary_damage": "Front end",
                            "secondary_damage": "Side",
                            "airbags": "Intact",
                            "keys": "Present",
                        },
                        {
                            "lot_id": "1-77777777",
                            "status": "ok",
                            "vin": "WA1EAAFY3R2000333",
                            "seller": "Geico",
                            "seller_approved": True,
                            "sale_doc": "Salvage (FL)",
                            "export_ok": True,
                            "primary_damage": "Front end",
                            "secondary_damage": "Water/Flood",
                        },
                        {
                            "lot_id": "1-66666666",
                            "status": "ok",
                            "vin": "WA1EAAFY4R2000444",
                            "seller": "Lone Star Motors",
                            "seller_approved": False,
                            "sale_doc": "Salvage (TX)",
                            "export_ok": True,
                            "primary_damage": "Rear",
                            "secondary_damage": "None",
                        },
                    ],
                }
            ),
            encoding="utf-8",
        )
        build_out = self.tmp / "build.json"
        rc = monitor.main(
            [
                "--repo-root", str(self.tmp),
                "build",
                "--search", "audi-q5-2021-2024",
                "--raw", str(raw_path),
                "--details", str(details_path),
                "--write-snapshot",
                "--update-cache",
                "--out", str(build_out),
                "--offline",
                "--known-index", str(self.known_path),
            ]
        )
        self.assertEqual(rc, 0)
        rep = json.loads(build_out.read_text(encoding="utf-8"))
        # Excluded: 1-77777777 (secondary flood), 1-66666666 (dealer)
        self.assertEqual(rep["excluded_by_reason"]["damage_secondary:water"], 1)
        self.assertEqual(rep["excluded_by_reason"]["seller_non_insurer:motors"], 1)
        # Only 1-88888888 is eligible for a new PR (1-99999999 blocked by rejected VIN!)
        self.assertEqual(rep["new_for_pr_count"], 1)
        self.assertEqual(rep["new_for_pr"][0]["lot_id"], "1-88888888")
        # Diff caught disappeared 0-46473155 and changed 0-46616776
        self.assertEqual([d["lot_id"] for d in rep["diff"]["disappeared_lots"]], ["0-46473155"])
        self.assertEqual(rep["diff"]["changed_lots"][0]["lot_id"], "0-46616776")
        self.assertIn("buy_now_usd", rep["diff"]["changed_lots"][0]["changes"])
        self.assertIn("auction_start_gmt", rep["diff"]["changed_lots"][0]["changes"])

        # Snapshot written with LF line endings (no CRLF!)
        snap_file = self.tmp / rep["snapshot_path"]
        self.assertTrue(snap_file.exists())
        self.assertNotIn(b"\r\n", snap_file.read_bytes())

        # Card & PR rendering check for 1-88888888 (checked secondary damage + live auction warning)
        common, _, q5_rules = monitor.load_configs(self.tmp, "audi-q5-2021-2024")
        card_md = monitor.render_lot_card(self.tmp, rep["new_for_pr"][0], "audi-q5-2021-2024", q5_rules, common, rep["snapshot_path"], rep["timestamp"])
        self.assertIn("Вторичное (bid.cars, Vehicle information): Side", card_md)
        self.assertIn("Подушки (Airbags): Intact", card_md)
        self.assertNotIn("Вторичное повреждение не проверено", card_md)
        pr_md = monitor.render_lot_pr(self.tmp, rep["new_for_pr"][0], rep["snapshot_path"], rep["observed_at"], common)
        self.assertIn("торги по лоту уже начались или завершились", pr_md)

        # Step C: Re-run `plan` on the EXACT same raw search -> cache hits must eliminate ALL 3 detail fetches!
        plan2_out = self.tmp / "plan2.json"
        rc = monitor.main(["--repo-root", str(self.tmp), "plan", "--search", "audi-q5-2021-2024", "--raw", str(raw_path), "--out", str(plan2_out), "--offline", "--known-index", str(self.known_path)])
        self.assertEqual(rc, 0)
        plan2 = json.loads(plan2_out.read_text(encoding="utf-8"))
        self.assertEqual(plan2["detail_urls"], [], "Repeat run should require 0 detail fetches due to cache!")
        self.assertGreaterEqual(plan2["cached_hits"], 2)

        # Step D: publish --dry-run
        rc = monitor.main(["--repo-root", str(self.tmp), "publish", "--report", str(build_out), "--dry-run"])
        self.assertEqual(rc, 0)

    def test_tsv_no_js_pipeline_and_normalizers(self) -> None:
        # Missing `# all=N` in TSV must fail with exit code 2 (incomplete)
        bad_tsv = self.tmp / "bad.tsv"
        bad_tsv.write_text(
            "lot_id\tvin\tmileage\tseller\tseller_approved\tsale_doc\texport_ok\tdamage\tstatus\tauction_start\n"
            "1-81111111\tWA1GAAFY5R2000555\t15.4k mi Actual\tGeico\tyes\tSalvage (OH)\tyes\tFront end\tRun and Drive\t2026-12-23 16:00 GMT+1\n",
            encoding="utf-8",
        )
        rc_bad = monitor.main(["--repo-root", str(self.tmp), "plan", "--search", "audi-q5-2021-2024", "--raw", str(bad_tsv), "--offline", "--known-index", str(self.known_path)])
        self.assertEqual(rc_bad, monitor.EXIT_INCOMPLETE)

        # Valid TSV search + details TSV with GMT+1 offset, $ ranges, `261HP`, `15,600 mi Actual`
        raw_tsv = self.tmp / "raw.tsv"
        raw_tsv.write_text(
            "# all=2 observed_at=2026-12-22T22:10:00Z\n"
            "lot_id\tvin\thp\tmileage\tseller\tseller_approved\tsale_doc\texport_ok\tlocation\tdamage\tstatus\test\tauction_start\tbid\tbuy_now\tsale_status\n"
            "1-81111111\tWA1GAAFY5R2000555\t261HP\t15,600 mi Actual\t---\t?\tSalvage (OH)\tyes\tCleveland (OH)\tFront end\tRun and Drive\t$11,200 - $16,400\t2026-12-23 16:00 GMT+1\t$500\t$14,500\tupcoming\n"
            "0-46616776\tWA1EAAFY0R2054190\t261HP\t15k\tArbella Insurance Company\tyes\tSalvage (MA)\tyes\tBoston South (MA)\tCollision | Left front\tRun and Drive\t$12,740 – $19,430\tDec 23, 2026 14:30 GMT\t$0\t\tupcoming\n",
            encoding="utf-8",
        )
        plan_out = self.tmp / "tsv_plan.json"
        rc_plan = monitor.main(["--repo-root", str(self.tmp), "plan", "--search", "audi-q5-2021-2024", "--raw", str(raw_tsv), "--out", str(plan_out), "--offline", "--known-index", str(self.known_path)])
        self.assertEqual(rc_plan, 0)
        plan = json.loads(plan_out.read_text(encoding="utf-8"))
        self.assertEqual(plan["source_mode"], "tsv")
        self.assertEqual([d["lot_id"] for d in plan["detail_urls"]], ["1-81111111"])

        det_tsv = self.tmp / "details.tsv"
        det_tsv.write_text(
            "lot_id\tvin\tseller\tseller_approved\tsale_doc\texport_ok\tprimary_damage\tsecondary_damage\tstatus\tairbags\tkeys\n"
            "1-81111111\tWA1GAAFY5R2000555\tInsurance Company\tyes\tSalvage (OH)\tyes\tFront end\tNone\tRun and Drive\tIntact\tPresent\n",
            encoding="utf-8",
        )
        build_out = self.tmp / "tsv_build.json"
        rc_build = monitor.main(
            [
                "--repo-root", str(self.tmp),
                "build",
                "--search", "audi-q5-2021-2024",
                "--raw", str(raw_tsv),
                "--details", str(det_tsv),
                "--write-snapshot",
                "--update-cache",
                "--out", str(build_out),
                "--offline",
                "--known-index", str(self.known_path),
            ]
        )
        self.assertEqual(rc_build, 0)
        rep = json.loads(build_out.read_text(encoding="utf-8"))
        self.assertEqual(rep["new_for_pr_count"], 1)
        lot = rep["new_for_pr"][0]
        self.assertEqual(lot["year"], 2024)  # Derived from VIN 10th char 'R'
        self.assertEqual(lot["mileage_k"], 16)  # 15,600 rounded half-up -> 16
        self.assertEqual(lot["est_min_usd"], 11200)
        self.assertEqual(lot["est_max_usd"], 16400)
        self.assertEqual(lot["current_bid_usd"], 500)
        self.assertEqual(lot["buy_now_usd"], 14500)
        self.assertEqual(lot["auction_start_gmt"], "2026-12-23 15:00")  # GMT+1 -> GMT
        self.assertEqual(lot["secondary_damage"], "None")

    def test_js_extractor_runs_under_node_mock_dom(self) -> None:
        js_test = REPO_ROOT / "tests" / "test_extract.mjs"
        if not js_test.exists():
            self.skipTest("tests/test_extract.mjs not present")
        proc = subprocess.run(["node", str(js_test)], cwd=str(REPO_ROOT), text=True, capture_output=True)
        self.assertEqual(proc.returncode, 0, f"JS extractor test failed:\n{proc.stdout}\n{proc.stderr}")


if __name__ == "__main__":
    unittest.main()
