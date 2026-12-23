"""Unit and E2E tests for tools/scoring.py and rules/scoring.yaml."""

from __future__ import annotations

import json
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
        cls.q5_rules = mini_yaml.load_yaml_file(REPO_ROOT / "rules" / "audi-q5-2021-2024.yaml")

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

        # Engine gap: 45 TFSI vs 40 TFSI = exactly +7.0 pts
        d_24_pr_40_16 = sc.compute_desirability(self.q5, 2024, "Premium", "40 TFSI", 16)
        self.assertEqual(d_24_pr_40_16["d_display"], 83.7)
        self.assertAlmostEqual(d_24_pr_16_base["d_raw"] - d_24_pr_40_16["d_raw"], 7.0, places=5)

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
        # WA1BBAFY5R2035022 -> Q5 code BB (low confidence -> trim=unknown, engine=40 TFSI)
        te = sc.extract_trim_and_engine("WA1BBAFY5R2035022", "unknown", self.q5_rules, self.q5)
        self.assertIsNone(te["trim"])
        self.assertEqual(te["engine"], "40 TFSI")
        d = sc.compute_desirability(self.q5, 2024, te["trim"], te["engine"], 60)
        self.assertTrue(d["provisional"])
        self.assertIsNone(d["d_raw"])
        self.assertEqual(d["missing"], ["trim"])
        # Exact interval width must equal 0.45 * 100 = 45.0
        self.assertAlmostEqual(d["d_max"] - d["d_min"], 45.0, places=1)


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


class TestEndToEndAndCardMarkers(unittest.TestCase):
    def test_audit_passes_on_real_repo(self) -> None:
        proc = subprocess.run(
            [sys.executable, str(REPO_ROOT / "tools" / "scoring.py"), "audit", "--offline"],
            cwd=str(REPO_ROOT),
            text=True,
            capture_output=True,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr + proc.stdout)
        out = json.loads(proc.stdout)
        self.assertTrue(out["ok"])
        self.assertEqual(
            set(out["profiles_checked"]),
            {"audi-q5-2021-2024", "audi-q3-2021-2024", "vw-tiguan-2022-2024"},
        )

    def test_non_destructive_card_and_pr_comment_coexistence_with_history(self) -> None:
        sample_card = (
            "---\nlot_id: 1-78334576\nsearch: audi-q5-2021-2024\nstatus: active\n---\n\n"
            "# 2021 Audi Q5 Premium Plus 45 TFSI — 1-78334576\n\n"
            "## Резюме\n\n"
            "<!-- history:summary:start -->\n- История OK\n<!-- history:summary:end -->\n\n"
            "## Аукцион\n\nТаблица\n\n"
            "## Открытые вопросы\n\n"
            "<!-- history:questions:start -->\n- Вопрос истории\n<!-- history:questions:end -->\n"
        )
        rendered = {
            "summary_md": f"{sc.CARD_SCORING_SUMMARY_START}\n- Скоринг OK\n{sc.CARD_SCORING_SUMMARY_END}",
            "detail_md": f"{sc.CARD_SCORING_DETAIL_START}\nДетали скоринга\n{sc.CARD_SCORING_DETAIL_END}",
            "questions_md": f"{sc.CARD_SCORING_QUESTIONS_START}\n- Вопрос скоринга\n{sc.CARD_SCORING_QUESTIONS_END}",
            "pr_comment_block": f"{sc.SCORING_COMMENT_START}\n### Скоринг\n{sc.SCORING_COMMENT_END}",
        }
        updated = sc.apply_scoring_card_updates(sample_card, rendered)
        # Re-applying must be idempotent and preserve history markers verbatim
        updated_twice = sc.apply_scoring_card_updates(updated, rendered)
        self.assertEqual(updated, updated_twice)
        self.assertIn("<!-- history:summary:start -->\n- История OK\n<!-- history:summary:end -->", updated)
        self.assertIn("<!-- history:questions:start -->\n- Вопрос истории\n<!-- history:questions:end -->", updated)
        self.assertIn("## Скоринг", updated)
        self.assertIn(sc.CARD_SCORING_DETAIL_START, updated)

        # Legacy unmarked ## Скоринг section is cleanly replaced without touching neighboring sections
        legacy_card = (
            "# Card\n\n## Резюме\n\n## Скоринг\n\nСтарый черновик v0.1 D=91.9\n\n## Смежные источники\n\n- Link\n\n## Открытые вопросы\n"
        )
        upgraded = sc.apply_scoring_card_updates(legacy_card, rendered)
        self.assertNotIn("v0.1", upgraded)
        self.assertIn("Детали скоринга", upgraded)
        self.assertIn("## Смежные источники\n\n- Link", upgraded)

        # PR single-comment merge preserves history block
        hist_comment = f"{hist.HISTORY_COMMENT_MARKER}\n### Аукционная история\n- Статус: On Approval"
        merged_1 = sc.merge_pr_comment_body(hist_comment, rendered["pr_comment_block"])
        merged_2 = sc.merge_pr_comment_body(merged_1, rendered["pr_comment_block"].replace("Скоринг", "Скоринг v2"))
        self.assertIn(hist.HISTORY_COMMENT_MARKER, merged_2)
        self.assertIn("Скоринг v2", merged_2)
        self.assertEqual(merged_2.count(sc.SCORING_COMMENT_START), 1)

    def test_e2e_build_and_publish_open_and_merged_cards(self) -> None:
        with tempfile.TemporaryDirectory(prefix="auctioneer_score_e2e_") as tmp:
            root = Path(tmp) / "repo"
            root.mkdir()
            subprocess.run(["git", "init", "-b", "main"], cwd=str(root), check=True, capture_output=True)
            subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(root), check=True, capture_output=True)
            subprocess.run(["git", "config", "user.name", "Test Agent"], cwd=str(root), check=True, capture_output=True)

            # Copy rules & searches
            shutil.copytree(REPO_ROOT / "rules", root / "rules")
            shutil.copytree(REPO_ROOT / "searches", root / "searches")
            (root / "snapshots" / "audi-q5-2021-2024").mkdir(parents=True)
            (root / "snapshots" / "audi-q5-2021-2024" / "2026-12-23T0646Z.csv").write_text(
                "lot_id,auction,year,trim,vin,mileage_k,mileage_conf,seller,seller_status,sale_doc,export_ok,location,damage,status,est_min_usd,est_max_usd,auction_start_gmt,current_bid_usd,buy_now_usd,url,secondary_damage,sale_status\n"
                "0-46336383,IAAI,2022,Premium Plus 45 TFSI,WA1EAAFY0N2126046,35,100,Progressive,insurer,Rebuildable (FL),yes,Miami-North (FL),Collision | Left side,Run and Drive,10670,15680,2026-12-24 14:30,0,15500,https://bid.cars/en/lot/0-46336383,,upcoming\n"
                "1-78334576,Copart,2021,Premium Plus 45 TFSI,WA1BAAFY1M2137977,24,100,Farmers,insurer,ST (VA),yes,Fredericksburg (VA),Front end,Run and Drive,10580,14480,2026-12-23 15:00,2400,,https://bid.cars/en/lot/1-78334576,,upcoming\n",
                encoding="utf-8",
            )
            (root / "state").mkdir()
            (root / "state" / "lot_facts.json").write_text(
                json.dumps({"schema_version": 1, "lots": {}}, indent=2) + "\n", encoding="utf-8"
            )
            (root / "state" / "lot_history.json").write_text(
                json.dumps({
                    "schema_version": 1,
                    "vehicles": {
                        "WA1BAAFY1M2137977": {
                            "lot_id": "1-78334576",
                            "sold_confirmed": False,
                            "seller_reserve_usd": 12259,
                            "current_resolved": {"current_bid_usd": 11000, "seller_reserve_usd": 12259, "buy_now_usd": None, "sale_type": "On Minimum Bid", "rounds_count": 1},
                        }
                    },
                }, indent=2) + "\n",
                encoding="utf-8",
            )

            # 1) MERGED card in main
            m_card = root / "registry" / "audi-q5-2021-2024" / "0-46336383.md"
            m_card.parent.mkdir(parents=True)
            m_card.write_text(
                "---\nlot_id: 0-46336383\nsearch: audi-q5-2021-2024\nauction: IAAI\nvin: WA1EAAFY0N2126046\nyear: 2022\ntrim: Premium Plus 45 TFSI\nmileage_k: 35\nstatus: active\n---\n\n# Card\n\n## Резюме\n\n## Открытые вопросы\n",
                encoding="utf-8",
            )
            subprocess.run(["git", "add", "."], cwd=str(root), check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "Init"], cwd=str(root), check=True, capture_output=True)

            # 2) OPEN card on branch lot/1-78334576
            subprocess.run(["git", "checkout", "-b", "lot/1-78334576"], cwd=str(root), check=True, capture_output=True)
            o_card = root / "registry" / "audi-q5-2021-2024" / "1-78334576.md"
            o_card.write_text(
                "---\nlot_id: 1-78334576\nsearch: audi-q5-2021-2024\nauction: Copart\nvin: WA1BAAFY1M2137977\nyear: 2021\ntrim: Premium Plus 45 TFSI\nmileage_k: 24\nstatus: active\n---\n\n# Card\n\n## Резюме\n\n## Открытые вопросы\n",
                encoding="utf-8",
            )
            subprocess.run(["git", "add", str(o_card)], cwd=str(root), check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "Add lot 1-78334576"], cwd=str(root), check=True, capture_output=True)
            subprocess.run(["git", "checkout", "main"], cwd=str(root), check=True, capture_output=True)

            # Build with write-state and publish --no-push
            rep_path = Path(tmp) / "report.json"
            p_build = subprocess.run(
                [sys.executable, str(REPO_ROOT / "tools" / "scoring.py"), "--repo-root", str(root), "build", "--offline", "--write-state", "--out", str(rep_path)],
                text=True,
                capture_output=True,
            )
            self.assertEqual(p_build.returncode, 0, msg=p_build.stderr + p_build.stdout)
            rep = json.loads(rep_path.read_text(encoding="utf-8"))
            self.assertEqual(rep["lots_count"], 2)
            by_id = {x["lot_id"]: x for x in rep["lots"]}
            self.assertEqual(by_id["0-46336383"]["desirability"]["d_display"], 94.2)
            self.assertEqual(by_id["1-78334576"]["desirability"]["d_display"], 96.2)
            self.assertEqual(by_id["1-78334576"]["value_assessment"]["reference_bid_usd"], 12259.0)
            self.assertIsNotNone(by_id["1-78334576"]["value_assessment"]["customs_2020_penalty_usd"])

            p_pub = subprocess.run(
                [sys.executable, str(REPO_ROOT / "tools" / "scoring.py"), "--repo-root", str(root), "publish", "--report", str(rep_path), "--no-push"],
                text=True,
                capture_output=True,
            )
            self.assertEqual(p_pub.returncode, 0, msg=p_pub.stderr + p_pub.stdout)
            self.assertIn(sc.CARD_SCORING_DETAIL_START, m_card.read_text(encoding="utf-8"))
            show_open = subprocess.run(
                ["git", "show", "lot/1-78334576:registry/audi-q5-2021-2024/1-78334576.md"],
                cwd=str(root),
                text=True,
                capture_output=True,
                check=True,
            )
            self.assertIn(sc.CARD_SCORING_DETAIL_START, show_open.stdout)


if __name__ == "__main__":
    unittest.main()
