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
                "schema_version": 2,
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
                "external_history_rounds": [],
            }
            oqs = ["Неизвестный/низкоуверенный код VIN (`trim: unknown`): проверить комплектацию и пополнить `rules/*.yaml`."] if trim == "unknown" else []
            l = {
                "schema_version": 2,
                "entity": "lot",
                "lot_id": lid,
                "vin": vin,
                "line": "vw-tiguan-2021-2021",
                "platform": "IAAI" if lid.startswith("0-") else "Copart",
                "url": f"https://bid.cars/en/lot/{lid}/2021-Volkswagen-Tiguan-{vin}",
                "iaai_item_id": None,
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
                },
                "history": None,
                "desire": {"provisional": True, "d_raw": None, "d_display": None, "d_min": 31.7, "d_max": 86.7, "missing": ["trim"], "weights": {"trim": 0.55, "mileage": 0.45}, "components": {"trim": None, "mileage": 70.4}} if trim == "unknown" else None,
                "repair": None,
                "value": None,
                "open_questions": oqs,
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

        # Verify SSOT cards and BOARD / export-json buckets!
        vehicles = reg.load_all_vehicles(self.tmp)
        lots = reg.load_all_lots(self.tmp)

        # 1) 0-46302653: SE, decision STILL `new` (not overwritten!), desire cleared, bucket hidden_out_of_criteria
        self.assertEqual(vehicles["3VV2B7AX9MM033560"]["vehicle"]["trim"], "SE")
        self.assertEqual(vehicles["3VV2B7AX9MM033560"]["vehicle"]["manufacture_year"], 2020)
        self.assertEqual(lots["0-46302653"]["decision"], "new")
        self.assertIsNone(lots["0-46302653"]["desire"])

        # 2) 1-79503096: SE R-Line Black, 2021, exact D computed, unknown_vin question cleared!
        self.assertEqual(vehicles["3VV2B7AX1MM110678"]["vehicle"]["trim"], "SE R-Line Black")
        self.assertEqual(vehicles["3VV2B7AX1MM110678"]["vehicle"]["manufacture_year"], 2021)
        self.assertFalse(lots["1-79503096"]["desire"]["provisional"])
        self.assertIsNotNone(lots["1-79503096"]["desire"]["d_display"])
        self.assertEqual(lots["1-79503096"]["open_questions"], [])

        # 3) 1-75455756: bidding preserved, 2020 customs cliff warning added!
        self.assertEqual(lots["1-75455756"]["decision"], "bidding")
        self.assertEqual(vehicles["3VV4B7AX2MM155900"]["vehicle"]["manufacture_year"], 2020)
        self.assertTrue(any("тройной акциз" in q for q in lots["1-75455756"]["open_questions"]))

        # Export JSON confirms 0-46302653 is automatically hidden_out_of_criteria!
        export_path = self.tmp / "data.json"
        self.assertEqual(reg.main(["--repo-root", str(self.tmp), "export-json", "--out", str(export_path)]), 0)
        bundle = json.loads(export_path.read_text(encoding="utf-8"))
        by_lot = {x["lot_id"]: x for x in bundle["lots"]}
        self.assertEqual(by_lot["0-46302653"]["board_bucket"], "hidden_out_of_criteria")
        self.assertEqual(by_lot["1-79503096"]["board_bucket"], "new")
        self.assertEqual(by_lot["1-75455756"]["board_bucket"], "bidding")

        # Re-running triage plan returns 0 targets!
        plan2 = triage.build_triage_plan(self.tmp, search_filter="vw-tiguan-2021-2021")
        self.assertEqual(plan2["total_targets"], 0)
        self.assertEqual(reg.main(["--repo-root", str(self.tmp), "audit"]), 0)

    def test_monitor_reuses_verified_vehicle_passport_for_relists_and_excludes_se(self) -> None:
        # First confirm 3VV2B7AX9MM033560 as SE and 3VV2B7AX1MM110678 as SE R-Line Black
        triage.apply_triage_observations(
            self.tmp,
            [
                {"lot_id": "0-46302653", "confirmed_trim": "SE", "manufacture_year": 2021},
                {"lot_id": "1-79503096", "confirmed_trim": "SE R-Line Black", "manufacture_year": 2021},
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
                    {"lot_id": "0-46302653", "confirmed_trim": "SE"},
                    {"lot_id": "1-79503096", "confirmed_trim": "TotallyFakeTrim"},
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
            "lots": [{"lot_id": "1-79503096", "confirmed_trim": "SE R-Line Black", "manufacture_year": 2021}],
        }), encoding="utf-8")
        rc = sc.main(["--repo-root", str(self.tmp), "desire", "--lots", "1-79503096", "--obs", str(obs_path), "--write"])
        self.assertEqual(rc, 0)
        vehicles = reg.load_all_vehicles(self.tmp)
        lots = reg.load_all_lots(self.tmp)
        self.assertEqual(vehicles["3VV2B7AX1MM110678"]["vehicle"]["trim"], "SE R-Line Black")
        self.assertFalse(lots["1-79503096"]["desire"]["provisional"])


if __name__ == "__main__":
    unittest.main()
