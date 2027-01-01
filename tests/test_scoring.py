"""Unit and E2E tests for tools/scoring.py and rules/scoring.yaml."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "tools"))

import history as hist  # noqa: E402
import mini_yaml  # noqa: E402
import scoring as sc  # noqa: E402


class TestDesirabilityCalibration(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.cfg = sc.load_scoring_config(REPO_ROOT)
        cls.q5 = cls.cfg["profiles"]["audi-q5-2021-2024"]
        cls.q3 = cls.cfg["profiles"]["audi-q3-2021-2024"]
        cls.tig = cls.cfg["profiles"]["vw-tiguan-2022-2024"]
        cls.tig21 = cls.cfg["profiles"]["vw-tiguan-2021-2021"]
        cls.m3 = cls.cfg["profiles"]["mazda-3-2021-2024"]
        cls.q5_rules = mini_yaml.load_yaml_file(REPO_ROOT / "rules" / "audi-q5-2021-2024.yaml")
        cls.tig21_rules = mini_yaml.load_yaml_file(REPO_ROOT / "rules" / "vw-tiguan-2021-2021.yaml")
        cls.m3_rules = mini_yaml.load_yaml_file(REPO_ROOT / "rules" / "mazda-3-2021-2024.yaml")

    def test_mileage_power_function_bounds_and_monotonicity(self) -> None:
        self.assertAlmostEqual(sc.compute_s_mileage(0, 75, 3), 100.0, places=6)
        self.assertAlmostEqual(sc.compute_s_mileage(50, 75, 3), 70.37037, places=4)
        self.assertAlmostEqual(sc.compute_s_mileage(75, 75, 3), 0.0, places=6)
        self.assertIsNone(sc.compute_s_mileage(-1, 75, 3))
        self.assertIsNone(sc.compute_s_mileage(76, 75, 3))
        self.assertIsNone(sc.compute_s_mileage(None, 75, 3))
        vals = [sc.compute_s_mileage(v, 75, 3) for v in (0, 15, 25, 35, 50, 60, 70, 75)]
        for a, b in zip(vals, vals[1:]):
            self.assertGreater(a, b)

    def test_q5_all_calibration_pairs_match_owner_preferences(self) -> None:
        # Pair 0: 2022 Premium Plus 35k > 2024 Premium 51k
        d_22_pp_35 = sc.compute_desirability(self.q5, 2022, "Premium Plus", "45 TFSI", 35)
        d_24_pr_51 = sc.compute_desirability(self.q5, 2024, "Premium", "45 TFSI", 51)
        self.assertEqual(d_22_pp_35["d_display"], 94.2)
        self.assertEqual(d_24_pr_51["d_display"], 80.0)
        self.assertGreater(d_22_pp_35["d_raw"], d_24_pr_51["d_raw"] + 10.0)

        # Pair 1: 2022 Prem+ 35k > 2024 Premium 16k base, but 2024 Premium 16k + Conv+Pano > 2022 Prem+ 35k
        d_24_pr_16_base = sc.compute_desirability(self.q5, 2024, "Premium", "45 TFSI", 16)
        d_24_pr_16_loaded = sc.compute_desirability(
            self.q5, 2024, "Premium", "45 TFSI", 16, confirmed_packages=["convenience", "panoramic_sunroof"]
        )
        self.assertEqual(d_24_pr_16_base["d_display"], 90.7)
        self.assertEqual(d_24_pr_16_loaded["d_display"], 97.4)
        self.assertGreater(d_22_pp_35["d_raw"], d_24_pr_16_base["d_raw"])
        self.assertGreater(d_24_pr_16_loaded["d_raw"], d_22_pp_35["d_raw"])

        # Pair 2: 2021 Prestige 36k >= 2023 Premium Plus 33k (close call, slight edge to Prestige)
        d_21_pre_36 = sc.compute_desirability(self.q5, 2021, "Prestige", "45 TFSI", 36)
        d_23_pp_33 = sc.compute_desirability(self.q5, 2023, "Premium Plus", "45 TFSI", 33)
        self.assertEqual(d_21_pre_36["d_display"], 96.1)
        self.assertEqual(d_23_pp_33["d_display"], 95.2)
        self.assertGreater(d_21_pre_36["d_raw"], d_23_pp_33["d_raw"])

        # Pair 3: 2023 Premium Plus 33k >> 2023 Prestige 60k
        d_23_pre_60 = sc.compute_desirability(self.q5, 2023, "Prestige", "45 TFSI", 60)
        self.assertEqual(d_23_pre_60["d_display"], 82.1)
        self.assertGreater(d_23_pp_33["d_raw"], d_23_pre_60["d_raw"] + 10.0)

        # Engine gap: 45 TFSI vs 40 TFSI = exactly +7.0 pts; 55 TFSI e (PHEV) = 100 (on par with 45 TFSI)
        d_24_pr_40_16 = sc.compute_desirability(self.q5, 2024, "Premium", "40 TFSI", 16)
        self.assertEqual(d_24_pr_40_16["d_display"], 83.7)
        self.assertAlmostEqual(d_24_pr_16_base["d_raw"] - d_24_pr_40_16["d_raw"], 7.0, places=5)
        d_24_pre_55_15 = sc.compute_desirability(self.q5, 2024, "Prestige", "55 TFSI e", 15)
        d_24_pre_45_15 = sc.compute_desirability(self.q5, 2024, "Prestige", "45 TFSI", 15)
        self.assertEqual(d_24_pre_55_15["components"]["engine"], 100.0)
        self.assertEqual(d_24_pre_55_15["d_raw"], d_24_pre_45_15["d_raw"])

    def test_q3_and_tiguan_calibration(self) -> None:
        d_q3_top = sc.compute_desirability(self.q3, 2024, "Premium Plus", "45 TFSI", 18)
        d_q3_low = sc.compute_desirability(self.q3, 2022, "Premium", "40 TFSI", 68)
        self.assertEqual(d_q3_top["d_display"], 99.5)
        self.assertEqual(d_q3_low["d_display"], 48.9)

        # Tiguan: w_year = 0 and w_engine = 0, so MY2022 == MY2024 at same trim & mileage
        d_tig_22 = sc.compute_desirability(self.tig, 2022, "SE R-Line Black", "2.0 TSI", 33)
        d_tig_24 = sc.compute_desirability(self.tig, 2024, "SE R-Line Black", "2.0 TSI", 33)
        self.assertEqual(d_tig_22["d_raw"], d_tig_24["d_raw"])
        self.assertEqual(d_tig_22["d_display"], 87.9)
        d_tig_sel = sc.compute_desirability(self.tig, 2024, "SEL R-Line", "2.0 TSI", 18)
        d_tig_wolf = sc.compute_desirability(self.tig, 2024, "Wolfsburg Edition", "2.0 TSI", 18)
        self.assertEqual(d_tig_sel["d_display"], 99.4)
        self.assertGreater(d_tig_sel["d_raw"], d_tig_wolf["d_raw"])
        self.assertAlmostEqual(d_tig_sel["d_raw"] - d_tig_wolf["d_raw"], 0.55 * 40.0, places=5)

    def test_unknown_trim_from_low_confidence_vin_emits_provisional_interval(self) -> None:
        # WA1BBAFY5R2035022 -> Q5 code BB is now confirmed via NHTSA vPIC (Premium Plus 40 TFSI)
        te_bb = sc.extract_trim_and_engine("WA1BBAFY5R2035022", "unknown", self.q5_rules, self.q5)
        self.assertEqual(te_bb["trim"], "Premium Plus")
        self.assertEqual(te_bb["engine"], "40 TFSI")

        # Unmapped Q5 VIN code with known engine -> trim=None, engine=40 TFSI -> provisional [D_min, D_max]
        te = sc.extract_trim_and_engine("WA1ZZAFY5R2035022", "unknown (40 TFSI)", self.q5_rules, self.q5)
        self.assertIsNone(te["trim"])
        self.assertEqual(te["engine"], "40 TFSI")
        d = sc.compute_desirability(self.q5, 2024, te["trim"], te["engine"], 60)
        self.assertTrue(d["provisional"])
        self.assertIsNone(d["d_raw"])
        self.assertEqual(d["missing"], ["trim"])
        # Exact interval width must equal 0.45 * 100 = 45.0
        self.assertAlmostEqual(d["d_max"] - d["d_min"], 45.0, places=1)

        # VW Tiguan MY2021 pos4=2 (ambiguous SE / SE R-Line Black / SEL):
        # 1) Before visual/sticker confirmation (card_trim="unknown") -> provisional interval
        te_u = sc.extract_trim_and_engine("3VV2B7AX0MM000001", "unknown", self.tig21_rules, self.tig21)
        self.assertIsNone(te_u["trim"])
        d_u = sc.compute_desirability(self.tig21, 2021, te_u["trim"], te_u["engine"], 33)
        self.assertTrue(d_u["provisional"])
        # 2) After visual/sticker confirmation in vehicle card ("SE R-Line Black") -> exact D!
        te_ok = sc.extract_trim_and_engine("3VV2B7AX0MM000001", "SE R-Line Black", self.tig21_rules, self.tig21)
        self.assertEqual(te_ok["trim"], "SE R-Line Black")
        d_ok = sc.compute_desirability(self.tig21, 2021, te_ok["trim"], te_ok["engine"], 33)
        self.assertFalse(d_ok["provisional"])
        self.assertEqual(d_ok["d_display"], 87.9)
        # 3) pos4=4 -> SEL Premium R-Line directly from VIN
        te_top = sc.extract_trim_and_engine("3VV4B7AX0MM000001", "SEL Premium R-Line", self.tig21_rules, self.tig21)
        self.assertEqual(te_top["trim"], "SEL Premium R-Line")
        d_top = sc.compute_desirability(self.tig21, 2021, te_top["trim"], te_top["engine"], 18)
        self.assertEqual(d_top["d_display"], 99.4)


class TestRestorationRiskAndGeorgiaValue(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.cfg = sc.load_scoring_config(REPO_ROOT)
        cls.va = cls.cfg["value_assessment"]
        cls.q5 = cls.cfg["profiles"]["audi-q5-2021-2024"]
        cls.common = mini_yaml.load_yaml_file(REPO_ROOT / "rules" / "common.yaml")

    def test_georgia_customs_law_1477_and_6y_cliff(self) -> None:
        c24 = sc.compute_georgia_customs(self.va, 1984, 2024, declaration_year=2027, gel_per_usd=2.59)
        c21 = sc.compute_georgia_customs(self.va, 1984, 2021, declaration_year=2027, gel_per_usd=2.59)
        c20 = sc.compute_georgia_customs(self.va, 1984, 2020, declaration_year=2027, gel_per_usd=2.59)

        self.assertFalse(c24["over_6y_cliff"])
        self.assertFalse(c21["over_6y_cliff"])
        self.assertTrue(c20["over_6y_cliff"])
        self.assertAlmostEqual(c21["excise_gel"], 2976.0, places=2)
        self.assertAlmostEqual(c20["excise_gel"], 8928.0, places=2)
        # Difference ~ $2,300
        self.assertGreater(c20["total_usd"] - c21["total_usd"], 2250.0)
        self.assertLess(c20["total_usd"] - c21["total_usd"], 2350.0)

    def test_value_assessment_matches_scoring_md_example_and_b_max_solver(self) -> None:
        v = sc.compute_value_assessment(
            va_cfg=self.va,
            profile=self.q5,
            auction="Copart",
            location="Fredericksburg (VA)",
            model_year=2022,
            is_clean_title=False,
            value_inputs={
                "bidcars_trucking_usd": 350,
                "ocean_freight_usd": 1550,
                "port_unloading_usd": 250,
                "insurance_usd": 200,
                "broker_fee_usd": 350,
                "repair_expected_usd": 3000,
                "repair_high_usd": 5000,
                "buffer_usd": 800,
                "effective_market_value_usd": 24000,
            },
            manufacture_year=2022,
            declaration_year=2027,
            gel_per_usd=2.59,
            eval_bid_usd=10000,
        )
        self.assertEqual(v["status"], "full")
        self.assertAlmostEqual(v["logistics"]["total_logistics_usd"], 2350.0, places=2)
        self.assertAlmostEqual(v["customs"]["total_usd"], 1382.24, places=1)
        self.assertIn("expected", v["scenarios"])
        self.assertIn("high", v["scenarios"])
        # Verify b_max invariant: C(b_max) <= T and C(b_max + step) > T
        b_max_15 = v["b_max"]["expected"]["discount_15pct"]
        self.assertIsNotNone(b_max_15)
        target_15 = 24000 * 0.85
        f_at = sc.compute_auction_fees(self.va, "Copart", b_max_15, broker_fee_usd=350)["total_fees_usd"]
        c_at = b_max_15 + f_at + v["logistics"]["total_logistics_usd"] + v["customs"]["total_usd"] + 3000 + 800
        f_next = sc.compute_auction_fees(self.va, "Copart", b_max_15 + 50, broker_fee_usd=350)["total_fees_usd"]
        c_next = (b_max_15 + 50) + f_next + v["logistics"]["total_logistics_usd"] + v["customs"]["total_usd"] + 3000 + 800
        self.assertLessEqual(c_at, target_15)
        self.assertGreater(c_next, target_15)

    def test_restoration_risk_dashboard_body_map_and_my2021_gate(self) -> None:
        gates = sc.extract_non_tech_gates(
            lot_meta={"year": 2021, "canonical_trim": "Prestige", "vehicle_status": "Stationary", "damage": "Front end"},
            fact={"export_ok": False, "sale_doc": "SM (NY)", "seller_status": "insurer", "keys": "Missing"},
            common_rules=self.common,
            profile=self.q5,
            obs={},
            declaration_year=2027,
        )
        codes = {g["code"] for g in gates}
        self.assertIn("my2021_manufacture_year_unverified", codes)
        self.assertIn("export_not_confirmed", codes)
        self.assertIn("doc_unverified", codes)
        self.assertIn("keys_missing", codes)
        self.assertIn("non_running_status", codes)
        self.assertIn("expensive_repair_trim", codes)

        # Full state names in Copart salvage docs like SC (Illinois) / ST (Virginia) must NOT raise doc_unverified
        gates_clean_sc = sc.extract_non_tech_gates(
            lot_meta={"year": 2023, "canonical_trim": "Premium Plus", "vehicle_status": "Run and Drive", "damage": "Rear"},
            fact={"export_ok": True, "sale_doc": "SC (Illinois)", "seller_status": "insurer"},
            common_rules=self.common,
            profile=self.q5,
            obs={},
            declaration_year=2027,
        )
        self.assertNotIn("doc_unverified", {g["code"] for g in gates_clean_sc})

        # Clean title with full state name (CT (Arizona)) must raise flag_check_doc, NOT doc_unverified
        gates_ct_az = sc.extract_non_tech_gates(
            lot_meta={"year": 2023, "canonical_trim": "Premium Plus", "vehicle_status": "Run and Drive", "damage": "Rear"},
            fact={"export_ok": True, "sale_doc": "CT (Arizona)", "seller_status": "insurer"},
            common_rules=self.common,
            profile=self.q5,
            obs={},
            declaration_year=2027,
        )
        codes_ct_az = {g["code"] for g in gates_ct_az}
        self.assertIn("flag_check_doc", codes_ct_az)
        self.assertNotIn("doc_unverified", codes_ct_az)

        # Parts-only qualifier inside parentheses must NEVER be stripped into a clean title
        gates_parts_only = sc.extract_non_tech_gates(
            lot_meta={"year": 2023, "canonical_trim": "Premium Plus", "vehicle_status": "Run and Drive", "damage": "Rear"},
            fact={"export_ok": True, "sale_doc": "Clear (Parts Only)", "seller_status": "insurer"},
            common_rules=self.common,
            profile=self.q5,
            obs={},
            declaration_year=2027,
        )
        codes_parts_only = {g["code"] for g in gates_parts_only}
        self.assertIn("doc_parts_only", codes_parts_only)
        self.assertNotIn("flag_check_doc", codes_parts_only)

        rr = sc.compute_restoration_risk(
            self.cfg,
            obs_rr={
                "dashboard": {"ignition_state": "engine_running", "warnings": ["airbag_srs", "check_engine"]},
                "body_map": {
                    "front_bumper": "missing_or_destroyed",
                    "hood": "deformed",
                    "headlight_left": "missing_or_destroyed",
                    "fender_front_left": "cosmetic",
                    "rear_bumper": "intact",
                },
                "scores": {
                    "structure": {"score": 25, "reason": "Лонжероны целы по фото"},
                    "srs": {"score": 50, "reason": "Руль сработал, лампа SRS"},
                    "powertrain": {"score": "unknown", "reason": "Горит Check Engine"},
                    "suspension_steering": {"score": 0, "reason": "Колёса ровно"},
                    "electronics_adas": {"score": 50, "reason": "Левая фара и радар в зоне удара"},
                },
            },
            gates=gates,
        )
        self.assertTrue(rr["provisional"])
        self.assertEqual(rr["unknown_criteria"], ["powertrain"])
        self.assertEqual(rr["body_map"]["severe_ratio_pct"], 60.0)
        self.assertEqual(rr["body_map"]["any_damage_ratio_pct"], 80.0)
        # Known weighted sum: 0.30*25 + 0.25*50 + 0.15*0 + 0.10*50 = 25.0; unknown powertrain weight 0.20 -> [25.0, 45.0]
        self.assertEqual(rr["r_min"], 25.0)
        self.assertEqual(rr["r_max"], 45.0)


class TestEndToEndAndIndependentAxes(unittest.TestCase):
    def test_audit_passes_dynamically_for_all_active_searches(self) -> None:
        import registry as reg  # noqa: WPS433

        proc = subprocess.run(
            [sys.executable, str(REPO_ROOT / "tools" / "scoring.py"), "audit", "--offline"],
            cwd=str(REPO_ROOT),
            text=True,
            capture_output=True,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr + proc.stdout)
        out = json.loads(proc.stdout)
        self.assertTrue(out["ok"])
        active_lines = {c["line"] for c in reg.load_searches(REPO_ROOT).values() if c["status"] == "active"}
        self.assertTrue(active_lines.issubset(set(out["profiles_checked"])))

    def test_independent_desire_repair_value_axes_never_overwrite_each_other(self) -> None:
        import registry as reg  # noqa: WPS433

        with tempfile.TemporaryDirectory(prefix="auctioneer_score_e2e_") as tmp:
            root = Path(tmp) / "repo"
            root.mkdir()
            shutil.copytree(REPO_ROOT / "rules", root / "rules")
            shutil.copytree(REPO_ROOT / "searches", root / "searches")
            for sf in (root / "searches").glob("*.yaml"):
                sf.write_text(
                    re.sub(r"(?m)^status:\s+\S+", "status: active", sf.read_text(encoding="utf-8")),
                    encoding="utf-8",
                    newline="\n",
                )

            v = {
                "schema_version": 3, "entity": "vehicle", "vin": "WA1BAAFY1M2137977", "line": "audi-q5-2021-2024",
                "vehicle": {"make": "Audi", "model": "Q5", "year": 2021, "manufacture_year": None, "manufacture_date_raw": None, "trim": "Premium Plus", "engine": "45 TFSI", "body": "SUV", "drive": "AWD", "confirmed_packages": [], "window_sticker_source": None, "first_seen_at": "2026-12-22T07:06:00Z"},
                "provenance": {},
                "external_history_rounds": [],
            }
            l = {
                "schema_version": 3, "entity": "lot", "lot_id": "1-78334576", "vin": "WA1BAAFY1M2137977", "line": "audi-q5-2021-2024",
                "platform": "Copart", "url": "https://bid.cars/en/lot/1-78334576",
                "first_seen_at": "2026-12-22T07:06:00Z", "last_seen_at": "2026-12-23T06:46:00Z", "first_snapshot": None,
                "auction_state": "pending_result", "decision": "watching", "decision_reason": None, "decision_at": None,
                "v_limit_usd": None, "counteroffer_usd": None,
                "listing": {"mileage_k": 24, "mileage_conf": 100, "odometer_status": "Actual", "seller": "Farmers", "seller_approved": True, "seller_status": "insurer", "sale_doc": "ST (VA)", "export_ok": True, "location": "Fredericksburg (VA)", "damage": "Front end", "secondary_damage": None, "secondary_checked": True, "vehicle_status": "Run and Drive", "airbags": "Intact", "keys": "Present", "est_min_usd": 10580, "est_max_usd": 14480, "auction_start_gmt": "2026-12-23 15:00", "current_bid_usd": 2400, "buy_now_usd": None, "open_questions": []},
                "media": None,
                "history": {"iaai_item_id": None, "last_checked_at": "2026-12-23T16:53:53Z", "sold_confirmed": False, "latest_status": "On Approval", "sale_type": "On Minimum Bid", "seller_reserve_usd": 12259, "current_resolved": {"current_bid_usd": 11000, "seller_reserve_usd": 12259, "buy_now_usd": None, "sale_type": "On Minimum Bid", "rounds_count": 1}, "rounds": [], "unresolved_conflicts": [], "coverage": {}},
                "repair": None, "value": None,
            }
            reg.save_vehicle_card(root, v, [l])
            reg.save_lot_card(root, l, v, sibling_lots=[l])

            sc_cfg = reg.load_scoring_config(root)

            # 1) Run DESIRE only (derived projection: not stored in YAML!)
            self.assertEqual(sc.main(["--repo-root", str(root), "desire", "--lots", "1-78334576", "--write"]), 0)
            after_d = reg.load_all_lots(root)["1-78334576"]
            v_after_d = reg.load_all_vehicles(root)["WA1BAAFY1M2137977"]
            self.assertNotIn("desire", after_d)
            self.assertEqual(reg.compute_lot_desire(v_after_d, after_d, sc_cfg)["d_display"], 96.2)
            self.assertIsNone(after_d["repair"])
            self.assertIsNone(after_d["value"])

            # 2) Run REPAIR only (with door jamb manufacture_year=2021 -> saved permanently to Vehicle card!)
            obs_r = Path(tmp) / "obs_r.json"
            obs_r.write_text(json.dumps({
                "schema_version": 1, "observed_at": "2026-12-24T12:00:00Z",
                "lots": [{
                    "lot_id": "1-78334576",
                    "manufacture_year": 2021,
                    "manufacture_date_raw": "04/21",
                    "evidence": "Photo 11: B-pillar certification label 04/21",
                    "restoration_risk": {
                        "dashboard": {"ignition_state": "engine_running", "warnings": []},
                        "body_map": {"front_bumper": "deformed", "hood": "intact"},
                        "scores": {
                            "structure": {"score": 25, "reason": "OK"},
                            "srs": {"score": 0, "reason": "Intact"},
                            "powertrain": {"score": 0, "reason": "OK"},
                            "suspension_steering": {"score": 0, "reason": "OK"},
                            "electronics_adas": {"score": 25, "reason": "Sensor"},
                        },
                    },
                }],
            }), encoding="utf-8")
            self.assertEqual(sc.main(["--repo-root", str(root), "repair", "--obs", str(obs_r), "--lots", "1-78334576", "--write"]), 0)
            after_r = reg.load_all_lots(root)["1-78334576"]
            self.assertEqual(after_r["repair"]["r_display"], 10.0)
            self.assertIsNone(after_r["value"])
            # Passport updated permanently on Vehicle card with provenance!
            v_after_r = reg.load_all_vehicles(root)["WA1BAAFY1M2137977"]
            self.assertEqual(v_after_r["vehicle"]["manufacture_year"], 2021)
            self.assertEqual(v_after_r["provenance"]["manufacture_year"]["source"], "door_sticker")
            self.assertEqual(reg.compute_lot_desire(v_after_r, after_r, sc_cfg)["d_display"], 96.2)

            # 3) Run VALUE only -> uses manufacture_year=2021, maps deprecated input `v_limit_usd` to `value.target_all_in_usd`,
            #    and NEVER touches Human Authority Boundary root `lot.v_limit_usd`!
            obs_v = Path(tmp) / "obs_v.json"
            obs_v.write_text(json.dumps({
                "schema_version": 1, "observed_at": "2026-12-24T12:05:00Z",
                "lots": [{
                    "lot_id": "1-78334576",
                    "value_inputs": {
                        "repair_expected_usd": 3000,
                        "repair_high_usd": 4500,
                        "effective_market_value_usd": 22000,
                        "v_limit_usd": 19500,
                    },
                }],
            }), encoding="utf-8")
            self.assertEqual(sc.main(["--repo-root", str(root), "value", "--obs", str(obs_v), "--lots", "1-78334576", "--write"]), 0)
            after_v = reg.load_all_lots(root)["1-78334576"]
            self.assertEqual(after_v["repair"]["r_display"], 10.0)  # untouched!
            self.assertEqual(after_v["value"]["status"], "full")
            self.assertEqual(after_v["value"]["reference_bid_usd"], 12259.0)
            self.assertIsNone(after_v["value"]["customs_2020_penalty_usd"])  # 2021 confirmed on Vehicle!
            self.assertIsNone(after_v["v_limit_usd"])  # Human Authority Boundary preserved!
            self.assertEqual(after_v["value"]["target_all_in_usd"], 19500)
            self.assertIsNotNone(after_v["value"]["b_max"]["expected"]["target_all_in"])
            self.assertFalse((root / "BOARD.md").exists())
            self.assertEqual(reg.main(["--repo-root", str(root), "audit"]), 0)

    def test_t3_value_human_authority_boundary_and_ssot_passport_precedence(self) -> None:
        import registry as reg  # noqa: WPS433

        with tempfile.TemporaryDirectory(prefix="auctioneer_score_t3_") as tmp:
            root = Path(tmp) / "repo"
            root.mkdir()
            shutil.copytree(REPO_ROOT / "rules", root / "rules")
            shutil.copytree(REPO_ROOT / "searches", root / "searches")
            for sf in (root / "searches").glob("*.yaml"):
                sf.write_text(
                    re.sub(r"(?m)^status:\s+\S+", "status: active", sf.read_text(encoding="utf-8")),
                    encoding="utf-8",
                    newline="\n",
                )

            # Seed vehicle where owner overrode trim to "Prestige" (even though VIN BA decodes to Premium Plus)
            v = {
                "schema_version": 3, "entity": "vehicle", "vin": "WA1BAAFY1M2137977", "line": "audi-q5-2021-2024",
                "vehicle": {
                    "make": "Audi", "model": "Q5", "year": 2021, "manufacture_year": 2021, "manufacture_date_raw": "04/21",
                    "trim": "Prestige", "engine": "45 TFSI", "body": "SUV", "drive": "AWD",
                    "confirmed_packages": [], "window_sticker_source": None, "first_seen_at": "2026-12-22T07:06:00Z",
                },
                "provenance": {
                    "trim": {"source": "owner", "actor": "owner", "lot_id": "1-78334576", "verified_at": "2026-12-26T00:00:00Z", "evidence": "Monroney"},
                    "manufacture_year": {"source": "door_sticker", "actor": "triage", "lot_id": "1-78334576", "verified_at": "2026-12-26T00:00:00Z", "evidence": "B-pillar 04/21"},
                },
                "external_history_rounds": [],
            }
            l = {
                "schema_version": 3, "entity": "lot", "lot_id": "1-78334576", "vin": "WA1BAAFY1M2137977", "line": "audi-q5-2021-2024",
                "platform": "Copart", "url": "https://bid.cars/en/lot/1-78334576",
                "first_seen_at": "2026-12-22T07:06:00Z", "last_seen_at": "2026-12-23T06:46:00Z", "first_snapshot": None,
                "auction_state": "upcoming", "decision": "bidding", "decision_reason": None, "decision_at": "2026-12-26T00:00:00Z",
                "v_limit_usd": 11000, "counteroffer_usd": None,
                "listing": {"mileage_k": 24, "mileage_conf": 100, "odometer_status": "Actual", "seller": "Farmers", "seller_approved": True, "seller_status": "insurer", "sale_doc": "ST (VA)", "export_ok": True, "location": "Fredericksburg (VA)", "damage": "Front end", "secondary_damage": None, "secondary_checked": True, "vehicle_status": "Run and Drive", "airbags": "Intact", "keys": "Present", "est_min_usd": 10580, "est_max_usd": 14480, "auction_start_gmt": "2026-12-29 15:00", "current_bid_usd": 2400, "buy_now_usd": None, "open_questions": []},
                "media": None, "history": None, "repair": None, "value": None,
            }
            reg.save_vehicle_card(root, v, [l])
            reg.save_lot_card(root, l, v, sibling_lots=[l])

            # 1) scoring.py value WITHOUT target_all_in_usd must NOT leak owner's root v_limit_usd=11000 into b_max!
            obs1 = Path(tmp) / "obs1.json"
            obs1.write_text(json.dumps({
                "schema_version": 1, "observed_at": "2026-12-27T00:00:00Z",
                "lots": [{"lot_id": "1-78334576", "value_inputs": {"repair_expected_usd": 3000, "effective_market_value_usd": 22000}}],
            }), encoding="utf-8")
            self.assertEqual(sc.main(["--repo-root", str(root), "value", "--obs", str(obs1), "--lots", "1-78334576", "--write"]), 0)
            after1 = reg.load_all_lots(root)["1-78334576"]
            self.assertEqual(after1["v_limit_usd"], 11000)
            self.assertIsNone(after1["value"]["target_all_in_usd"])
            self.assertNotIn("target_all_in", after1["value"]["b_max"]["expected"])

            # 2) scoring.py value WITH target_all_in_usd=19500 stores inside value block and NEVER overwrites root v_limit_usd=11000!
            obs2 = Path(tmp) / "obs2.json"
            obs2.write_text(json.dumps({
                "schema_version": 1, "observed_at": "2026-12-27T00:05:00Z",
                "lots": [{"lot_id": "1-78334576", "value_inputs": {"target_all_in_usd": 19500}}],
            }), encoding="utf-8")
            self.assertEqual(sc.main(["--repo-root", str(root), "value", "--obs", str(obs2), "--lots", "1-78334576", "--write"]), 0)
            after2 = reg.load_all_lots(root)["1-78334576"]
            self.assertEqual(after2["v_limit_usd"], 11000)  # owner limit untouched!
            self.assertEqual(after2["value"]["target_all_in_usd"], 19500)
            self.assertIsNotNone(after2["value"]["b_max"]["expected"]["target_all_in"])

            # 3) scoring.py prefers SSOT vehicle.trim ("Prestige") over local decode_vin ("Premium Plus")!
            rep_d = Path(tmp) / "rep_d.json"
            self.assertEqual(sc.main(["--repo-root", str(root), "desire", "--lots", "1-78334576", "--out", str(rep_d)]), 0)
            d_data = json.loads(rep_d.read_text(encoding="utf-8"))
            self.assertEqual(d_data["lots"][0]["canonical_trim"], "Prestige")
            self.assertEqual(d_data["lots"][0]["desire"]["components"]["trim"], 100.0)

            # 4) Invalid confirmed_trim in scoring obs fails validation via apply_vehicle_facts (EXIT_ERROR, no mutation)
            obs_bad = Path(tmp) / "obs_bad.json"
            obs_bad.write_text(json.dumps({
                "schema_version": 1, "observed_at": "2026-12-27T00:10:00Z",
                "lots": [{"lot_id": "1-78334576", "confirmed_trim": "FakeTrimXYZ", "evidence": "bad"}],
            }), encoding="utf-8")
            self.assertEqual(
                sc.main(["--repo-root", str(root), "desire", "--obs", str(obs_bad), "--lots", "1-78334576", "--write"]),
                sc.EXIT_ERROR,
            )
            self.assertEqual(reg.load_all_vehicles(root)["WA1BAAFY1M2137977"]["vehicle"]["trim"], "Prestige")
            self.assertEqual(reg.main(["--repo-root", str(root), "audit"]), 0)

    def test_apply_report_to_registry_is_atomic_and_preserves_notes(self) -> None:
        import registry as reg  # noqa: WPS433

        with tempfile.TemporaryDirectory(prefix="auctioneer_score_atomic_") as tmp:
            root = Path(tmp) / "repo"
            root.mkdir()
            shutil.copytree(REPO_ROOT / "rules", root / "rules")
            shutil.copytree(REPO_ROOT / "searches", root / "searches")
            for sf in (root / "searches").glob("*.yaml"):
                sf.write_text(
                    re.sub(r"(?m)^status:\s+\S+", "status: active", sf.read_text(encoding="utf-8")),
                    encoding="utf-8",
                    newline="\n",
                )

            seed = [
                ("WA1BAAFY1M2137977", "1-78334576", "Заметка авто 1", "Заметка лота 1"),
                ("WA1BAAFY2M2137978", "1-78334577", "Заметка авто 2", "Заметка лота 2"),
            ]
            for vin, lid, v_note, l_note in seed:
                v = {
                    "schema_version": 3, "entity": "vehicle", "vin": vin, "line": "audi-q5-2021-2024",
                    "vehicle": {"make": "Audi", "model": "Q5", "year": 2021, "manufacture_year": None, "manufacture_date_raw": None, "trim": "Premium Plus", "engine": "45 TFSI", "body": "SUV", "drive": "AWD", "confirmed_packages": [], "window_sticker_source": None, "first_seen_at": "2026-12-22T07:06:00Z"},
                    "provenance": {"trim": {"source": "vin_rules_high", "actor": "monitor", "lot_id": lid, "verified_at": "2026-12-22T07:06:00Z", "evidence": None}},
                    "external_history_rounds": [],
                    "_notes": f"## Заметки\n\n{v_note}",
                }
                l = {
                    "schema_version": 3, "entity": "lot", "lot_id": lid, "vin": vin, "line": "audi-q5-2021-2024",
                    "platform": "Copart", "url": f"https://bid.cars/en/lot/{lid}",
                    "first_seen_at": "2026-12-22T07:06:00Z", "last_seen_at": "2026-12-23T06:46:00Z", "first_snapshot": None,
                    "auction_state": "upcoming", "decision": "watching", "decision_reason": None, "decision_at": None,
                    "v_limit_usd": None, "counteroffer_usd": None,
                    "listing": {"mileage_k": 24, "mileage_conf": 100, "odometer_status": "Actual", "seller": "Farmers", "seller_approved": True, "seller_status": "insurer", "sale_doc": "ST (VA)", "export_ok": True, "location": "Fredericksburg (VA)", "damage": "Front end", "secondary_damage": None, "secondary_checked": True, "vehicle_status": "Run and Drive", "airbags": "Intact", "keys": "Present", "est_min_usd": 10580, "est_max_usd": 14480, "auction_start_gmt": "2026-12-30 15:00", "current_bid_usd": 2400, "buy_now_usd": None, "open_questions": []},
                    "media": None, "history": None, "repair": None, "value": None,
                    "_notes": f"## Заметки\n\n{l_note}",
                }
                reg.save_vehicle_card(root, v, [l])
                reg.save_lot_card(root, l, v, sibling_lots=[l])

            lot1_path = root / "registry" / "lots" / "audi-q5-2021-2024" / "1-78334576.md"
            veh1_path = root / "registry" / "vehicles" / "audi-q5-2021-2024" / "WA1BAAFY1M2137977.md"
            board_path = root / "BOARD.md"
            board_path.write_text("# BOARD spec sentinel\n", encoding="utf-8", newline="\n")
            lot1_before = lot1_path.read_text(encoding="utf-8")
            veh1_before = veh1_path.read_text(encoding="utf-8")
            board_before = board_path.read_text(encoding="utf-8")

            # Batch where lot #1 is valid (repair + manufacture_year) and lot #2 fails validation (missing evidence on confirmed_trim)
            bad_obs = Path(tmp) / "bad_batch.json"
            bad_obs.write_text(json.dumps({
                "schema_version": 1, "observed_at": "2026-12-27T14:00:00Z",
                "lots": [
                    {
                        "lot_id": "1-78334576",
                        "manufacture_year": 2021,
                        "manufacture_date_raw": "04/21",
                        "evidence": "Photo 10: B-pillar label 04/21",
                        "restoration_risk": {
                            "dashboard": {"ignition_state": "engine_running", "warnings": []},
                            "body_map": {"front_bumper": "deformed"},
                            "scores": {
                                "structure": {"score": 25, "reason": "OK"},
                                "srs": {"score": 0, "reason": "OK"},
                                "powertrain": {"score": 0, "reason": "OK"},
                                "suspension_steering": {"score": 0, "reason": "OK"},
                                "electronics_adas": {"score": 25, "reason": "OK"},
                            },
                        },
                    },
                    {
                        "lot_id": "1-78334577",
                        "confirmed_trim": "Prestige",
                        # Missing evidence -> apply_vehicle_facts raises ValueError on 2nd lot!
                    },
                ],
            }), encoding="utf-8")
            self.assertEqual(
                sc.main(["--repo-root", str(root), "repair", "--obs", str(bad_obs), "--lots", "1-78334576,1-78334577", "--write"]),
                sc.EXIT_ERROR,
            )

            # ZERO partial writes on disk: lot #1, vehicle #1, and BOARD.md must be byte-for-byte identical!
            self.assertEqual(lot1_path.read_text(encoding="utf-8"), lot1_before)
            self.assertEqual(veh1_path.read_text(encoding="utf-8"), veh1_before)
            self.assertEqual(board_path.read_text(encoding="utf-8"), board_before)

            # Fix lot #2 by providing valid evidence -> full batch succeeds AND preserves all ## Заметки on vehicles & lots!
            good_obs = Path(tmp) / "good_batch.json"
            payload = json.loads(bad_obs.read_text(encoding="utf-8"))
            payload["lots"][1]["evidence"] = "Photo 4: HUD + matrix headlights"
            good_obs.write_text(json.dumps(payload), encoding="utf-8")
            self.assertEqual(
                sc.main(["--repo-root", str(root), "repair", "--obs", str(good_obs), "--lots", "1-78334576,1-78334577", "--write"]),
                0,
            )

            lots_after = reg.load_all_lots(root)
            vehs_after = reg.load_all_vehicles(root)
            self.assertEqual(lots_after["1-78334576"]["repair"]["r_display"], 10.0)
            self.assertEqual(vehs_after["WA1BAAFY1M2137977"]["vehicle"]["manufacture_year"], 2021)
            self.assertEqual(vehs_after["WA1BAAFY2M2137978"]["vehicle"]["trim"], "Prestige")
            self.assertIn("Заметка авто 1", veh1_path.read_text(encoding="utf-8"))
            self.assertIn("Заметка лота 1", lot1_path.read_text(encoding="utf-8"))
            self.assertIn("Заметка авто 2", (root / "registry" / "vehicles" / "audi-q5-2021-2024" / "WA1BAAFY2M2137978.md").read_text(encoding="utf-8"))
            self.assertIn("Заметка лота 2", (root / "registry" / "lots" / "audi-q5-2021-2024" / "1-78334577.md").read_text(encoding="utf-8"))
            self.assertEqual(reg.main(["--repo-root", str(root), "audit"]), 0)

    def test_value_uses_clean_title_schedule_for_full_state_ct_and_not_for_parts_only(self) -> None:
        import registry as reg  # noqa: WPS433

        with tempfile.TemporaryDirectory(prefix="auctioneer_score_saledoc_") as tmp:
            root = Path(tmp) / "repo"
            root.mkdir()
            shutil.copytree(REPO_ROOT / "rules", root / "rules")
            shutil.copytree(REPO_ROOT / "searches", root / "searches")
            for sf in (root / "searches").glob("*.yaml"):
                sf.write_text(
                    re.sub(r"(?m)^status:\s+\S+", "status: active", sf.read_text(encoding="utf-8")),
                    encoding="utf-8",
                    newline="\n",
                )

            seed = [
                ("WA1BAAFY3P2137981", "1-78334581", "CT (Arizona)"),
                ("WA1BAAFY5P2137982", "1-78334582", "Clear (Parts Only)"),
            ]
            for vin, lid, sale_doc in seed:
                v = {
                    "schema_version": 3, "entity": "vehicle", "vin": vin, "line": "audi-q5-2021-2024",
                    "vehicle": {"make": "Audi", "model": "Q5", "year": 2023, "manufacture_year": 2023, "manufacture_date_raw": "03/23", "trim": "Premium Plus", "engine": "45 TFSI", "body": "SUV", "drive": "AWD", "confirmed_packages": [], "window_sticker_source": None, "first_seen_at": "2026-12-28T00:00:00Z"},
                    "provenance": {},
                    "external_history_rounds": [],
                }
                l = {
                    "schema_version": 3, "entity": "lot", "lot_id": lid, "vin": vin, "line": "audi-q5-2021-2024",
                    "platform": "Copart", "url": f"https://bid.cars/en/lot/{lid}",
                    "first_seen_at": "2026-12-28T00:00:00Z", "last_seen_at": "2026-12-28T00:00:00Z", "first_snapshot": None,
                    "auction_state": "upcoming", "decision": "watching", "decision_reason": None, "decision_at": None,
                    "v_limit_usd": None, "counteroffer_usd": None,
                    "listing": {"mileage_k": 20, "mileage_conf": 100, "odometer_status": "Actual", "seller": "Insurance Company", "seller_approved": True, "seller_status": "insurer", "sale_doc": sale_doc, "export_ok": True, "location": "Phoenix (AZ)", "damage": "Rear", "secondary_damage": "None", "secondary_checked": True, "vehicle_status": "Run and Drive", "airbags": "Intact", "keys": "Present", "est_min_usd": 12000, "est_max_usd": 17000, "auction_start_gmt": "2026-12-30 15:00", "current_bid_usd": 5000, "buy_now_usd": None, "open_questions": []},
                    "media": None, "history": None, "repair": None, "value": None,
                }
                reg.save_vehicle_card(root, v, [l])
                reg.save_lot_card(root, l, v, sibling_lots=[l])

            rep_out = Path(tmp) / "rep_v.json"
            self.assertEqual(
                sc.main(["--repo-root", str(root), "value", "--lots", "1-78334581,1-78334582", "--out", str(rep_out)]),
                0,
            )
            rep = json.loads(rep_out.read_text(encoding="utf-8"))
            by_id = {x["lot_id"]: x for x in rep["lots"]}
            # CT (Arizona) -> is_clean_title=True -> copart_clean fee schedule
            self.assertEqual(by_id["1-78334581"]["value"]["fees_at_ref_bid"]["schedule"], "copart_clean")
            # Clear (Parts Only) -> parts_only (is_clean_title=False) -> copart_salvage fee schedule
            self.assertEqual(by_id["1-78334582"]["value"]["fees_at_ref_bid"]["schedule"], "copart_salvage")

    def test_scoring_publish_and_write_report_contract_with_git_sync(self) -> None:
        import git_sync  # noqa: WPS433
        import registry as reg  # noqa: WPS433

        with tempfile.TemporaryDirectory(prefix="auctioneer_score_gitsync_") as tmp:
            root = Path(tmp) / "repo"
            origin = Path(tmp) / "origin.git"
            scratch = Path(tmp) / "scratch"
            root.mkdir()
            origin.mkdir()
            scratch.mkdir()
            shutil.copytree(REPO_ROOT / "rules", root / "rules")
            shutil.copytree(REPO_ROOT / "searches", root / "searches")
            for sf in (root / "searches").glob("*.yaml"):
                sf.write_text(
                    re.sub(r"(?m)^status:\s+\S+", "status: active", sf.read_text(encoding="utf-8")),
                    encoding="utf-8",
                    newline="\n",
                )

            v = {
                "schema_version": 3, "entity": "vehicle", "vin": "WA1BAAFY1M2137977", "line": "audi-q5-2021-2024",
                "vehicle": {"make": "Audi", "model": "Q5", "year": 2021, "manufacture_year": 2021, "manufacture_date_raw": "04/21", "trim": "Premium Plus", "engine": "45 TFSI", "body": "SUV", "drive": "AWD", "confirmed_packages": [], "window_sticker_source": None, "first_seen_at": "2026-12-22T07:06:00Z"},
                "provenance": {"manufacture_year": {"source": "door_sticker", "actor": "triage", "lot_id": "1-78334576", "verified_at": "2026-12-22T07:06:00Z", "evidence": "04/21"}},
                "external_history_rounds": [],
            }
            l = {
                "schema_version": 3, "entity": "lot", "lot_id": "1-78334576", "vin": "WA1BAAFY1M2137977", "line": "audi-q5-2021-2024",
                "platform": "Copart", "url": "https://bid.cars/en/lot/1-78334576",
                "first_seen_at": "2026-12-22T07:06:00Z", "last_seen_at": "2026-12-23T06:46:00Z", "first_snapshot": None,
                "auction_state": "upcoming", "decision": "watching", "decision_reason": None, "decision_at": None,
                "v_limit_usd": None, "counteroffer_usd": None,
                "listing": {"mileage_k": 24, "mileage_conf": 100, "odometer_status": "Actual", "seller": "Farmers", "seller_approved": True, "seller_status": "insurer", "sale_doc": "ST (VA)", "export_ok": True, "location": "Fredericksburg (VA)", "damage": "Front end", "secondary_damage": None, "secondary_checked": True, "vehicle_status": "Run and Drive", "airbags": "Intact", "keys": "Present", "est_min_usd": 10580, "est_max_usd": 14480, "auction_start_gmt": "2026-12-30 15:00", "current_bid_usd": 2400, "buy_now_usd": None, "open_questions": []},
                "media": None, "history": None, "repair": None, "value": None,
            }
            reg.save_vehicle_card(root, v, [l])
            reg.save_lot_card(root, l, v, sibling_lots=[l])

            def _git(cwd: Path, *args: str) -> str:
                return subprocess.run(["git", *args], cwd=str(cwd), text=True, capture_output=True, check=True).stdout.strip()

            (root / ".github").mkdir(parents=True, exist_ok=True)
            shutil.copy2(REPO_ROOT / ".github" / "ownership.json", root / ".github" / "ownership.json")
            _git(origin, "init", "--bare", "-b", "main")
            _git(root, "init", "-b", "main")
            _git(root, "config", "user.name", "Scoring Bot")
            _git(root, "config", "user.email", "scoring@example.com")
            _git(root, "remote", "add", "origin", str(origin))
            _git(root, "add", ".")
            _git(root, "commit", "-m", "Seed")
            _git(root, "push", "-u", "origin", "main")

            # 1) scoring.py repair (read-only) -> scoring.py publish --out -> git_sync publish --from-report
            obs_r = scratch / "obs_r.json"
            obs_r.write_text(json.dumps({
                "schema_version": 1, "observed_at": "2026-12-29T10:00:00Z",
                "lots": [{
                    "lot_id": "1-78334576",
                    "restoration_risk": {
                        "dashboard": {"ignition_state": "engine_running", "warnings": []},
                        "body_map": {"front_bumper": "deformed"},
                        "scores": {
                            "structure": {"score": 25, "reason": "OK"},
                            "srs": {"score": 0, "reason": "OK"},
                            "powertrain": {"score": 0, "reason": "OK"},
                            "suspension_steering": {"score": 0, "reason": "OK"},
                            "electronics_adas": {"score": 25, "reason": "OK"},
                        },
                    },
                }],
            }), encoding="utf-8")
            rep_r = scratch / "rep_r.json"
            pub_r = scratch / "pub_r.json"
            self.assertEqual(sc.main(["--repo-root", str(root), "repair", "--obs", str(obs_r), "--lots", "1-78334576", "--out", str(rep_r)]), 0)
            self.assertEqual(sc.main(["--repo-root", str(root), "publish", "--report", str(rep_r), "--out", str(pub_r)]), 0)
            pub_data = json.loads(pub_r.read_text(encoding="utf-8"))
            self.assertTrue(pub_data["published"])
            self.assertNotIn("committed", pub_data)
            self.assertIn("registry/lots/audi-q5-2021-2024/1-78334576.md", pub_data["modified_files"])
            self.assertIn("registry/vehicles/audi-q5-2021-2024/WA1BAAFY1M2137977.md", pub_data["modified_files"])
            self.assertTrue(pub_data["commit_subject"].startswith("Scoring (REPAIR) "))
            self.assertEqual(git_sync.main(["publish", "--zone", "core", "--repo-root", str(root), "--from-report", str(pub_r)]), 0)
            self.assertEqual(_git(root, "status", "--porcelain"), "")

            # 2) scoring.py value --write --out -> git_sync publish --from-report directly
            obs_v = scratch / "obs_v.json"
            obs_v.write_text(json.dumps({
                "schema_version": 1, "observed_at": "2026-12-29T10:05:00Z",
                "lots": [{
                    "lot_id": "1-78334576",
                    "value_inputs": {"repair_expected_usd": 3000, "effective_market_value_usd": 22000},
                }],
            }), encoding="utf-8")
            rep_v = scratch / "rep_v.json"
            self.assertEqual(sc.main(["--repo-root", str(root), "value", "--obs", str(obs_v), "--lots", "1-78334576", "--write", "--out", str(rep_v)]), 0)
            v_data = json.loads(rep_v.read_text(encoding="utf-8"))
            self.assertIn("registry/lots/audi-q5-2021-2024/1-78334576.md", v_data["modified_files"])
            self.assertTrue(v_data["commit_subject"].startswith("Scoring (VALUE) "))
            self.assertEqual(git_sync.main(["publish", "--zone", "core", "--repo-root", str(root), "--from-report", str(rep_v)]), 0)
            self.assertEqual(_git(root, "status", "--porcelain"), "")
            self.assertEqual(len(_git(root, "log", "--oneline").splitlines()), 3)

    def test_scoring_discover_uses_fresher_listing_prices_over_stale_history(self) -> None:
        import registry as reg

        root = Path(tempfile.mkdtemp(prefix="auctioneer-sc-fresh-"))
        self.addCleanup(lambda: shutil.rmtree(root, ignore_errors=True))
        shutil.copytree(REPO_ROOT / "rules", root / "rules")
        shutil.copytree(REPO_ROOT / "searches", root / "searches")
        for sf in (root / "searches").glob("*.yaml"):
            sf.write_text(
                re.sub(r"(?m)^status:\s+\S+", "status: active", sf.read_text(encoding="utf-8")),
                encoding="utf-8",
                newline="\n",
            )
        v = {
            "schema_version": 3, "entity": "vehicle", "vin": "WA1EAAFY0R2054999", "line": "audi-q5-2021-2024",
            "vehicle": {"make": "Audi", "model": "Q5", "year": 2024, "manufacture_year": 2024, "manufacture_date_raw": "03/24", "trim": "Premium Plus", "engine": "45 TFSI", "body": "SUV", "drive": "AWD", "confirmed_packages": [], "window_sticker_source": None, "first_seen_at": "2026-12-22T07:06:00Z"},
            "provenance": {"manufacture_year": {"source": "door_sticker", "actor": "triage", "lot_id": "0-46510460", "verified_at": "2026-12-22T07:06:00Z", "evidence": "03/24"}},
            "external_history_rounds": [],
        }
        l = {
            "schema_version": 3, "entity": "lot", "lot_id": "0-46510460", "vin": "WA1EAAFY0R2054999", "line": "audi-q5-2021-2024",
            "platform": "IAAI", "url": "https://bid.cars/en/lot/0-46510460",
            "first_seen_at": "2026-12-22T07:06:00Z", "last_seen_at": "2027-01-01T13:05:00Z", "first_snapshot": None,
            "auction_state": "upcoming", "decision": "watching", "decision_reason": None, "decision_at": None,
            "v_limit_usd": None, "counteroffer_usd": None,
            "listing": {
                "mileage_k": 20, "mileage_conf": 100, "odometer_status": "Actual", "seller": "Geico",
                "seller_approved": True, "seller_status": "insurer", "sale_doc": "Salvage (OH)", "export_ok": True,
                "location": "Columbus (OH)", "damage": "Front end", "secondary_damage": None, "secondary_checked": True,
                "vehicle_status": "Run and Drive", "airbags": "Intact", "keys": "Present",
                "est_min_usd": 12000, "est_max_usd": 17000, "auction_start_gmt": "2027-01-04 15:30",
                "current_bid_usd": 15500, "buy_now_usd": 13750, "open_questions": [],
            },
            "media": None,
            "history": {
                "iaai_item_id": None, "last_checked_at": "2026-12-25T12:00:00Z", "sold_confirmed": False,
                "latest_status": "Upcoming", "sale_type": "On Minimum Bid", "seller_reserve_usd": 16000,
                "current_resolved": {
                    "live_at_gmt": "2026-12-28T15:30:00Z", "current_bid_usd": 25, "buy_now_usd": 16975,
                    "seller_reserve_usd": 16000, "sale_type": "On Minimum Bid", "rounds_count": 1,
                },
                "rounds": [], "unresolved_conflicts": [], "coverage": {},
            },
            "repair": None, "value": None,
        }
        reg.save_vehicle_card(root, v, [l])
        reg.save_lot_card(root, l, v, sibling_lots=[l])

        cfg = sc.load_scoring_config(root)
        lots_out = sc._enrich_discovered_lots(root, cfg, lots_filter={"0-46510460"})
        self.assertEqual(len(lots_out), 1)
        lp = lots_out[0]["live_prices"]
        self.assertEqual(lp["current_bid_usd"], 15500.0)
        self.assertEqual(lp["buy_now_usd"], 13750.0)
        self.assertEqual(lp["seller_reserve_usd"], 16000.0)

    def test_mazda3_desire_calibration_and_value_compact_logistics_and_2488cc_customs(self) -> None:
        import registry as reg

        cfg = sc.load_scoring_config(REPO_ROOT)
        m3 = cfg["profiles"]["mazda-3-2021-2024"]
        q5 = cfg["profiles"]["audi-q5-2021-2024"]
        va = cfg["value_assessment"]

        # 1) Carbon Edition 2021-2023 equals Preferred; 2024 Carbon Edition is strictly higher (+4.5 pts)
        for yr in (2021, 2022, 2023):
            d_pref = sc.compute_desirability(m3, yr, "Preferred", "2.5 NA", 30)
            d_ce = sc.compute_desirability(m3, yr, "Carbon Edition", "2.5 NA", 30)
            self.assertEqual(d_ce["d_raw"], d_pref["d_raw"], f"MY{yr} CE must equal Preferred")
        d_pref24 = sc.compute_desirability(m3, 2024, "Preferred", "2.5 NA", 30)
        d_ce24 = sc.compute_desirability(m3, 2024, "Carbon Edition", "2.5 NA", 30)
        self.assertAlmostEqual(d_ce24["d_raw"] - d_pref24["d_raw"], 0.45 * 10.0, places=5)
        self.assertEqual(d_ce24["d_display"], 81.9)

        # 2) Carbon Turbo 2024 is strictly lower than 2.5 Turbo 2021-2023 at equal mileage
        d_t22 = sc.compute_desirability(m3, 2022, "2.5 Turbo", "2.5 Turbo", 30)
        d_ct24 = sc.compute_desirability(m3, 2024, "2.5 Carbon Turbo", "2.5 Turbo", 30)
        d_tpp24 = sc.compute_desirability(m3, 2024, "2.5 Turbo Premium Plus", "2.5 Turbo", 30)
        self.assertEqual(d_tpp24["d_display"], 97.8)
        self.assertEqual(d_t22["d_display"], 91.0)
        self.assertEqual(d_ct24["d_display"], 87.0)
        self.assertGreater(d_t22["d_raw"], d_ct24["d_raw"])

        # 3) Engine gap: 2.5 Turbo vs 2.5 NA = exactly +6.0 pts at same s_trim & mileage
        self.assertAlmostEqual(
            sc.compute_desirability(m3, 2024, "2.5 Turbo Premium Plus", "2.5 Turbo", 30)["d_raw"]
            - sc.compute_desirability(m3, 2024, "2.5 Turbo Premium Plus", "2.5 NA", 30)["d_raw"],
            6.0,
            places=5,
        )

        # 4) Live scout contrast pairs ranking
        d_046307 = sc.compute_desirability(m3, 2024, "2.5 Carbon Turbo", "2.5 Turbo", 16)
        d_046698 = sc.compute_desirability(m3, 2022, "Premium", "2.5 NA", 50)
        d_046864 = sc.compute_desirability(m3, 2022, "Preferred", "2.5 NA", 25)
        d_046545 = sc.compute_desirability(m3, 2021, "2.5 Turbo", "2.5 Turbo", 59)
        d_046432 = sc.compute_desirability(m3, 2021, "Preferred", "2.5 NA", 41)
        d_046941 = sc.compute_desirability(m3, 2022, "2.5 Turbo", "2.5 Turbo", 66)
        d_175776 = sc.compute_desirability(m3, 2021, "Preferred", "2.5 NA", 57)
        ordered = [d_046307, d_046698, d_046864, d_046545, d_046432, d_046941, d_175776]
        self.assertEqual([x["d_display"] for x in ordered], [88.9, 79.1, 77.0, 76.2, 72.5, 69.4, 62.9])
        for a, b in zip(ordered, ordered[1:]):
            self.assertGreater(a["d_raw"], b["d_raw"])

        # 5) VALUE: compact ocean tariff (-$250 vs SUV) and 2,488 cc Georgia customs (age 6 vs age 7 cliff)
        v_m3_21 = sc.compute_value_assessment(va, m3, "IAAI", "Columbus (OH)", 2021, eval_bid_usd=5000)
        v_q5_21 = sc.compute_value_assessment(va, q5, "IAAI", "Columbus (OH)", 2021, eval_bid_usd=5000)
        self.assertEqual(v_m3_21["logistics"]["vehicle_size"], "compact")
        self.assertEqual(v_m3_21["logistics"]["ocean_source"], "ocean_sedan_usd")
        self.assertEqual(v_m3_21["logistics"]["ocean_freight_usd"], 1300.0)
        self.assertEqual(v_q5_21["logistics"]["ocean_freight_usd"], 1550.0)
        self.assertAlmostEqual(
            v_q5_21["logistics"]["total_logistics_usd"] - v_m3_21["logistics"]["total_logistics_usd"],
            250.0,
            places=2,
        )
        self.assertEqual(v_m3_21["customs"]["engine_cc"], 2488)
        self.assertAlmostEqual(v_m3_21["customs"]["total_usd"], 1688.69, delta=1.0)
        self.assertIsNotNone(v_m3_21["customs_2020_build_risk"])
        self.assertAlmostEqual(v_m3_21["customs_2020_build_risk"]["total_usd"], 4572.95, delta=1.0)
        self.assertAlmostEqual(v_m3_21["customs_2020_penalty_usd"], 2884.26, delta=1.0)

        # 6) Dynamic excise cliff warning (~+$2 900 for 2488 cc vs ~+$2 300 for 1984 cc)
        veh_m3_2020 = {
            "line": "mazda-3-2021-2024",
            "vehicle": {"year": 2021, "manufacture_year": 2020, "manufacture_date_raw": "11/20", "trim": "Preferred"},
        }
        w_m3 = reg.collect_lot_warnings({"line": "mazda-3-2021-2024", "listing": {}}, veh_m3_2020, cfg)
        self.assertTrue(any("+~$2 900" in w for w in w_m3["passport"]), w_m3["passport"])
        gates_m3 = sc.extract_non_tech_gates(
            {"year": 2021, "canonical_trim": "Premium"}, {}, mini_yaml.load_yaml_file(REPO_ROOT / "rules" / "common.yaml"), m3, {}, 2027, 6
        )
        self.assertTrue(any("+$2 900" in g["message"] for g in gates_m3), gates_m3)
        self.assertTrue(any(g["code"] == "expensive_repair_trim" for g in gates_m3), gates_m3)


if __name__ == "__main__":
    unittest.main()
