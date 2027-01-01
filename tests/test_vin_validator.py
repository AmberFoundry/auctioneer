"""Offline unit and integration tests for Auctioneer's NHTSA vPIC fallback validator."""

from __future__ import annotations

import copy
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "tools"))

import domain_rules  # noqa: E402
import monitor  # noqa: E402
import vin_validator  # noqa: E402


def _raw_vpic(**overrides: str) -> dict[str, str]:
    base = {fld: "" for fld in vin_validator.VPIC_RAW_FIELDS}
    base["ErrorCode"] = "0"
    base["BodyClass"] = "Sport Utility Vehicle (SUV)/Multi-Purpose Vehicle (MPV)"
    base.update(overrides)
    return base


class TestVpicNormalization(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.common, cls.q5_search, cls.q5_rules = monitor.load_configs(REPO_ROOT, "audi-q5-2021-2024")
        _, cls.q3_search, cls.q3_rules = monitor.load_configs(REPO_ROOT, "audi-q3-2021-2024")
        _, cls.tig_search, cls.tig_rules = monitor.load_configs(REPO_ROOT, "vw-tiguan-2022-2024")
        _, cls.tig21_search, cls.tig21_rules = monitor.load_configs(REPO_ROOT, "vw-tiguan-2021-2021")
        _, cls.m3_search, cls.m3_rules = monitor.load_configs(REPO_ROOT, "mazda-3-2021-2024")

    def test_q5_bb_e2_g2_and_sportback_normalization(self) -> None:
        r_bb = vin_validator.normalize_vpic_raw(
            _raw_vpic(Make="AUDI", Model="Q5", ModelYear="2024", Series="SUV", Trim="quattro Premium Plus", DriveType="AWD/All-Wheel Drive", EngineHP="201"),
            self.q5_rules,
            expected_year=2024,
            horsepower=201,
        )
        self.assertEqual(r_bb["status"], "resolved")
        self.assertEqual(r_bb["trim"], "Premium Plus")
        self.assertEqual(r_bb["engine"], "40 TFSI")
        self.assertEqual(r_bb["body"], "SUV")
        self.assertEqual(r_bb["drive"], "AWD")

        # 2022 E2 uses "S Line e quattro Premium Plus" with Model="Q5" and ElectrificationLevel="PHEV..."
        r_e2_22 = vin_validator.normalize_vpic_raw(
            _raw_vpic(
                Make="AUDI", Model="Q5", ModelYear="2022", Series="SUV",
                Trim="S Line e quattro Premium Plus", DriveType="AWD/All-Wheel Drive",
                EngineHP="362", ElectrificationLevel="PHEV (Plug-in Hybrid Electric Vehicle)",
            ),
            self.q5_rules,
            expected_year=2022,
        )
        self.assertEqual(r_e2_22["status"], "resolved")
        self.assertEqual(r_e2_22["trim"], "Premium Plus")
        self.assertEqual(r_e2_22["engine"], "55 TFSI e")

        # 2024 G2 uses Model="Q5 e"
        r_g2 = vin_validator.normalize_vpic_raw(
            _raw_vpic(
                Make="AUDI", Model="Q5 e", ModelYear="2024", Series="SUV",
                Trim="S Line quattro Premium", DriveType="AWD/All-Wheel Drive",
                EngineHP="362", ElectrificationLevel="PHEV (Plug-in Hybrid Electric Vehicle)",
            ),
            self.q5_rules,
            expected_year=2024,
        )
        self.assertEqual(r_g2["status"], "resolved")
        self.assertEqual(r_g2["trim"], "Premium")
        self.assertEqual(r_g2["engine"], "55 TFSI e")

        # Sportback comes from Series="Sportback" even though BodyClass says SUV/MPV
        r_sb = vin_validator.normalize_vpic_raw(
            _raw_vpic(
                Make="AUDI", Model="Q5", ModelYear="2023", Series="Sportback",
                Trim="S Line quattro Prestige", DriveType="AWD/All-Wheel Drive", EngineHP="261",
            ),
            self.q5_rules,
            expected_year=2023,
        )
        self.assertEqual(r_sb["status"], "resolved")
        self.assertEqual(r_sb["body"], "Sportback")
        self.assertEqual(r_sb["trim"], "Prestige")
        self.assertEqual(r_sb["engine"], "45 TFSI")

    def test_canadian_non_us_trims_stay_unmapped(self) -> None:
        r_q5_ca = vin_validator.normalize_vpic_raw(
            _raw_vpic(Make="AUDI", Model="Q5", ModelYear="2021", Trim="quattro Progressiv", DriveType="AWD/All-Wheel Drive", EngineHP="261"),
            self.q5_rules,
            expected_year=2021,
        )
        self.assertEqual(r_q5_ca["status"], "unmapped")
        self.assertIsNone(r_q5_ca["trim"])

        r_q3_ca = vin_validator.normalize_vpic_raw(
            _raw_vpic(Make="AUDI", Model="Q3", ModelYear="2022", Series="SUV", Trim="quattro Technik", DriveType="AWD/All-Wheel Drive", EngineHP="228"),
            self.q3_rules,
            expected_year=2022,
        )
        self.assertEqual(r_q3_ca["status"], "unmapped")
        self.assertIsNone(r_q3_ca["trim"])

    def test_tiguan_aliases_and_ambiguous_multi_trim_guard(self) -> None:
        # 2022 code 4 -> "4Motion SEL Premium R-Line" maps to canonical "SEL R-Line" in 2022-2024 rules
        r_sel22 = vin_validator.normalize_vpic_raw(
            _raw_vpic(Make="VOLKSWAGEN", Model="Tiguan", ModelYear="2022", Trim="4Motion SEL Premium R-Line", DriveType="AWD/All-Wheel Drive", EngineHP="184"),
            self.tig_rules,
            expected_year=2022,
        )
        self.assertEqual(r_sel22["status"], "resolved")
        self.assertEqual(r_sel22["trim"], "SEL R-Line")
        self.assertEqual(r_sel22["drive"], "AWD")

        # 2023/2024 code 4 -> "4Motion SEL R-Line Black" maps to "SEL R-Line"
        r_sel24 = vin_validator.normalize_vpic_raw(
            _raw_vpic(Make="VOLKSWAGEN", Model="Tiguan", ModelYear="2024", Trim="4Motion SEL R-Line Black", DriveType="AWD/All-Wheel Drive", EngineHP="184"),
            self.tig_rules,
            expected_year=2024,
        )
        self.assertEqual(r_sel24["status"], "resolved")
        self.assertEqual(r_sel24["trim"], "SEL R-Line")

        # 2024 code 5 -> Wolfsburg Edition AWD
        r_w5 = vin_validator.normalize_vpic_raw(
            _raw_vpic(Make="VOLKSWAGEN", Model="Tiguan", ModelYear="2024", Trim="4Motion Wolfsburg Edition", DriveType="AWD/All-Wheel Drive", EngineHP="184"),
            self.tig_rules,
            expected_year=2024,
        )
        self.assertEqual(r_w5["status"], "resolved")
        self.assertEqual(r_w5["trim"], "Wolfsburg Edition")
        self.assertEqual(r_w5["drive"], "AWD")

        # 2024 buggy "4Motion SE Wolfsburg Edition" is NOT in known_trims -> safely rejected as unmapped!
        r_bug = vin_validator.normalize_vpic_raw(
            _raw_vpic(Make="VOLKSWAGEN", Model="Tiguan", ModelYear="2024", Trim="4Motion SE Wolfsburg Edition", DriveType="AWD/All-Wheel Drive", EngineHP="184"),
            self.tig_rules,
            expected_year=2024,
        )
        self.assertEqual(r_bug["status"], "unmapped")
        self.assertIsNone(r_bug["trim"])

        # MY2021 pos4=2 comma-separated multi-trim string -> ambiguous, never resolved!
        r_amb = vin_validator.normalize_vpic_raw(
            _raw_vpic(Make="VOLKSWAGEN", Model="Tiguan", ModelYear="2021", Trim="4Motion SE, SE R-Line Black, SEL", DriveType="AWD/All-Wheel Drive", EngineHP="184"),
            self.tig21_rules,
            expected_year=2021,
        )
        self.assertEqual(r_amb["status"], "ambiguous")
        self.assertIsNone(r_amb["trim"])

    def test_mazda3_hatchback_sedan_4x2_and_engine_trim_aliases(self) -> None:
        # 2021 JM1BPBJY -> Hatchback AWD, Trim="Mazda3" + 227HP -> 2.5 Turbo (NOT 2.5 S)
        r_turbo = vin_validator.normalize_vpic_raw(
            _raw_vpic(
                Make="MAZDA", Model="Mazda3", ModelYear="2021",
                BodyClass="Hatchback/Liftback/Notchback", DriveType="4WD/4-Wheel Drive/4x4",
                Trim="Mazda3", EngineHP="227",
            ),
            self.m3_rules,
            expected_year=2021,
            horsepower=227,
        )
        self.assertEqual(r_turbo["status"], "resolved")
        self.assertEqual(r_turbo["body"], "Hatchback")
        self.assertEqual(r_turbo["drive"], "AWD")
        self.assertEqual(r_turbo["engine"], "2.5 Turbo")
        self.assertEqual(r_turbo["trim"], "2.5 Turbo")

        # 2021 JM1BPAJL -> Hatchback FWD (DriveType="4x2"), Trim="Mazda3" + 186HP -> 2.5 S
        r_base = vin_validator.normalize_vpic_raw(
            _raw_vpic(
                Make="MAZDA", Model="Mazda3", ModelYear="2021",
                BodyClass="Hatchback/Liftback/Notchback", DriveType="4x2",
                Trim="Mazda3", EngineHP="186",
            ),
            self.m3_rules,
            expected_year=2021,
        )
        self.assertEqual(r_base["status"], "resolved")
        self.assertEqual(r_base["body"], "Hatchback")
        self.assertEqual(r_base["drive"], "FWD")
        self.assertEqual(r_base["engine"], "2.5 NA")
        self.assertEqual(r_base["trim"], "2.5 S")

        # 2024 Select Sport Package + 4x2 -> Select FWD; strip_prefixes/suffixes on 2021 Preferred
        r_sel = vin_validator.normalize_vpic_raw(
            _raw_vpic(
                Make="MAZDA", Model="Mazda3", ModelYear="2024",
                BodyClass="Hatchback/Liftback/Notchback", DriveType="4x2",
                Trim="Select Sport Package", EngineHP="191",
            ),
            self.m3_rules,
            expected_year=2024,
        )
        self.assertEqual(r_sel["status"], "resolved")
        self.assertEqual(r_sel["trim"], "Select")
        self.assertEqual(r_sel["drive"], "FWD")

        r_pref21 = vin_validator.normalize_vpic_raw(
            _raw_vpic(
                Make="MAZDA", Model="Mazda3", ModelYear="2021",
                BodyClass="Hatchback/Liftback/Notchback", DriveType="4x2",
                Trim="Mazda3 with Preferred Package", EngineHP="186",
            ),
            self.m3_rules,
            expected_year=2021,
        )
        self.assertEqual(r_pref21["status"], "resolved")
        self.assertEqual(r_pref21["trim"], "Preferred")

        # 2024 Carbon Turbo + 2023 Turbo Premium Plus + 2021 100th Anniversary + Sedan BodyClass
        r_ct = vin_validator.normalize_vpic_raw(
            _raw_vpic(
                Make="MAZDA", Model="Mazda3", ModelYear="2024",
                BodyClass="Hatchback/Liftback/Notchback", DriveType="4WD/4-Wheel Drive/4x4",
                Trim="Carbon Turbo", EngineHP="227",
            ),
            self.m3_rules,
            expected_year=2024,
        )
        self.assertEqual(r_ct["status"], "resolved")
        self.assertEqual(r_ct["trim"], "2.5 Carbon Turbo")

        r_tpp = vin_validator.normalize_vpic_raw(
            _raw_vpic(
                Make="MAZDA", Model="Mazda3", ModelYear="2023",
                BodyClass="Hatchback/Liftback/Notchback", DriveType="4WD/4-Wheel Drive/4x4",
                Trim="Premium Plus Package", EngineHP="227",
            ),
            self.m3_rules,
            expected_year=2023,
        )
        self.assertEqual(r_tpp["status"], "resolved")
        self.assertEqual(r_tpp["trim"], "2.5 Turbo Premium Plus")

        r_100 = vin_validator.normalize_vpic_raw(
            _raw_vpic(
                Make="MAZDA", Model="Mazda3", ModelYear="2021",
                BodyClass="Hatchback/Liftback/Notchback", DriveType="4WD/4-Wheel Drive/4x4",
                Trim="100th Anniversary", EngineHP="227",
            ),
            self.m3_rules,
            expected_year=2021,
        )
        self.assertEqual(r_100["status"], "resolved")
        self.assertEqual(r_100["trim"], "2.5 Turbo Premium Plus")

        r_sedan = vin_validator.normalize_vpic_raw(
            _raw_vpic(
                Make="MAZDA", Model="Mazda3", ModelYear="2024",
                BodyClass="Sedan/Saloon", DriveType="4x2",
                Trim="Preferred Package", EngineHP="191",
            ),
            self.m3_rules,
            expected_year=2024,
        )
        self.assertEqual(r_sedan["status"], "resolved")
        self.assertEqual(r_sedan["body"], "Sedan")
        self.assertEqual(r_sedan["drive"], "FWD")
        self.assertEqual(r_sedan["trim"], "Preferred")

    def test_error_codes_and_make_model_mismatch_rejected(self) -> None:
        r_err14 = vin_validator.normalize_vpic_raw(
            _raw_vpic(ErrorCode="0,14", Make="AUDI", Model="", ModelYear="2021", Series="SUV", Trim="quattro Premium"),
            self.q5_rules,
            expected_year=2021,
        )
        self.assertEqual(r_err14["status"], "error")

        r_wrong_model = vin_validator.normalize_vpic_raw(
            _raw_vpic(Make="AUDI", Model="SQ5", ModelYear="2024", Series="SUV", Trim="quattro Prestige", EngineHP="349"),
            self.q5_rules,
            expected_year=2024,
        )
        self.assertEqual(r_wrong_model["status"], "mismatch")


class TestVpicFallbackIntegration(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="auctioneer-vpic-test-"))
        self.common, self.q5_search, self.q5_rules = monitor.load_configs(REPO_ROOT, "audi-q5-2021-2024")
        _, self.tig_search, self.tig_rules = monitor.load_configs(REPO_ROOT, "vw-tiguan-2022-2024")
        _, self.tig21_search, self.tig21_rules = monitor.load_configs(REPO_ROOT, "vw-tiguan-2021-2021")

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_high_confidence_and_possible_trims_never_call_vpic(self) -> None:
        # 1. Known high-confidence Tiguan MY2024 `2` and `M` MUST NOT trigger vPIC
        d_tig2 = domain_rules.decode_vin("3VV2B7AX0RM000001", self.tig_rules, horsepower=184)
        self.assertEqual(vin_validator.needs_vpic_fallback(d_tig2), (False, None))

        # 2. Known ambiguous Tiguan MY2021 `2` (has possible_trims) MUST NOT trigger vPIC
        d_t21 = domain_rules.decode_vin("3VV2B7AX0MM000001", self.tig21_rules, horsepower=184)
        self.assertTrue(d_t21["has_possible_trims"])
        self.assertEqual(vin_validator.needs_vpic_fallback(d_t21), (False, None))

        # 3. Audi Q5 MY2021 `EA` IS outside `EA.years: [2022, 2023, 2024]` -> DOES trigger vPIC!
        d_ea21 = domain_rules.decode_vin("WA1EAAFY0M2000001", self.q5_rules, horsepower=261)
        self.assertTrue(d_ea21["year_out_of_rule_years"])
        self.assertEqual(vin_validator.needs_vpic_fallback(d_ea21), (True, "year_out_of_rule_years"))

    def test_evaluate_lots_vpic_fallback_caching_sportback_and_canadian_downgrade(self) -> None:
        # Simulate stripped rules missing G2 and 4A, and BB set to low
        rules = copy.deepcopy(self.q5_rules)
        rules["vin_map"].pop("G2", None)
        rules["vin_map"].pop("4A", None)
        rules["vin_map"]["BB"]["confidence"] = "low"

        calls: list[list[tuple[str, int | None]]] = []

        def fake_fetcher(pairs: list[tuple[str, int | None]]) -> list[dict[str, str]]:
            calls.append(list(pairs))
            out: list[dict[str, str]] = []
            for vin, yr in pairs:
                code = vin[3:5]
                if code == "4A":
                    out.append(_raw_vpic(Make="AUDI", Model="Q5", ModelYear=str(yr), Series="Sportback", Trim="S Line quattro Premium", DriveType="AWD/All-Wheel Drive", EngineHP="261"))
                elif code == "G2":
                    out.append(_raw_vpic(Make="AUDI", Model="Q5 e", ModelYear=str(yr), Series="SUV", Trim="S Line quattro Premium", DriveType="AWD/All-Wheel Drive", EngineHP="362", ElectrificationLevel="PHEV (Plug-in Hybrid Electric Vehicle)"))
                elif code == "BB":
                    out.append(_raw_vpic(Make="AUDI", Model="Q5", ModelYear=str(yr), Series="SUV", Trim="quattro Premium Plus", DriveType="AWD/All-Wheel Drive", EngineHP="201"))
                elif code == "EA" and yr == 2021:
                    out.append(_raw_vpic(Make="AUDI", Model="Q5", ModelYear="2021", Series="", Trim="quattro Progressiv", DriveType="AWD/All-Wheel Drive", EngineHP="261"))
                else:
                    raise AssertionError(f"Unexpected VIN sent to vPIC: {vin} ({yr})")
            return out

        raw = {
            "status": "ok",
            "observed_at": "2026-12-26T10:00:00Z",
            "lots": [
                # High-conf EA 2024 -> must NOT hit vPIC!
                {"lot_id": "0-10000001", "vin": "WA1EAAFY0R2054190", "year": 2024, "horsepower": 261, "mileage_k": 20, "seller": "Geico", "seller_approved": True, "sale_doc": "Salvage (OH)", "export_ok": True, "damage": "Front end", "secondary_damage": "None", "status": "Run and Drive"},
                # Missing 4A Sportback -> vPIC identifies Sportback -> excluded by body_excluded:Sportback!
                {"lot_id": "0-10000002", "vin": "WA14AAFY3N2047305", "year": 2022, "horsepower": 261, "mileage_k": 33, "seller": "Geico", "seller_approved": True, "sale_doc": "Salvage (OH)", "export_ok": True, "damage": "Front end", "secondary_damage": "None", "status": "Run and Drive"},
                # Missing G2 PHEV -> vPIC resolves to Premium 55 TFSI e + rule suggestion!
                {"lot_id": "0-10000003", "vin": "WA1G2AFY9R2108818", "year": 2024, "horsepower": 362, "mileage_k": 20, "seller": "Geico", "seller_approved": True, "sale_doc": "Salvage (OH)", "export_ok": True, "damage": "Front end", "secondary_damage": "None", "status": "Run and Drive"},
                # Two different 2024 BB VINs -> share ONE VDS cache key WA1BBAFY:2024!
                {"lot_id": "0-10000004", "vin": "WA1BBAFY5R2035022", "year": 2024, "horsepower": 201, "mileage_k": 40, "seller": "Geico", "seller_approved": True, "sale_doc": "Salvage (OH)", "export_ok": True, "damage": "Front end", "secondary_damage": "None", "status": "Run and Drive"},
                {"lot_id": "0-10000005", "vin": "WA1BBAFY8R2122915", "year": 2024, "horsepower": 201, "mileage_k": 35, "seller": "Geico", "seller_approved": True, "sale_doc": "Salvage (OH)", "export_ok": True, "damage": "Front end", "secondary_damage": "None", "status": "Run and Drive"},
                # 2021 EA (outside EA.years) -> vPIC returns Canadian Progressiv -> downgraded to unknown!
                {"lot_id": "0-10000006", "vin": "WA1EAAFY0M2000099", "year": 2021, "horsepower": 261, "mileage_k": 30, "seller": "Geico", "seller_approved": True, "sale_doc": "Salvage (OH)", "export_ok": True, "damage": "Front end", "secondary_damage": "None", "status": "Run and Drive"},
            ],
        }
        cache_path = self.tmp / "vpic_cache.json"
        empty_reg = {"lots": {}, "vins": {}, "facts": {}, "excluded_cache": {"lots": {}}}

        ev1 = monitor.evaluate_lots(
            raw, self.common, self.q5_search, rules, empty_reg,
            vpic_mode="auto", vpic_cache_path=cache_path, vpic_fetcher=fake_fetcher,
        )
        # Exactly 1 batch call with 4 unique VDS keys (4A:2022, BB:2024 deduplicated, EA:2021, G2:2024)
        self.assertEqual(len(calls), 1)
        self.assertEqual(len(calls[0]), 4)
        self.assertEqual(ev1["vpic_fetched_count"], 4)
        self.assertEqual(ev1["vpic_cache_hits"], 0)
        self.assertEqual(ev1["excluded_by_reason"].get("body_excluded:Sportback"), 1)

        passing_by_id = {p["lot_id"]: p for p in ev1["passing"]}
        self.assertNotIn("0-10000002", passing_by_id)
        self.assertEqual(passing_by_id["0-10000003"]["trim"], "Premium 55 TFSI e")
        self.assertEqual(passing_by_id["0-10000003"]["_meta"]["decode_source"], "vpic_fallback")
        self.assertEqual(passing_by_id["0-10000004"]["trim"], "Premium Plus 40 TFSI")
        self.assertEqual(passing_by_id["0-10000005"]["trim"], "Premium Plus 40 TFSI")
        # Canadian 2021 EA safely downgraded to unknown!
        self.assertEqual(passing_by_id["0-10000006"]["trim"], "unknown")
        self.assertEqual(len(ev1["unknown_vin_codes"]), 1)
        self.assertEqual(ev1["unknown_vin_codes"][0]["lot_id"], "0-10000006")

        # Rule suggestions cover 4A, BB, G2
        sugg_codes = {s["code"] for s in ev1["vpic_rule_suggestions"]}
        self.assertEqual(sugg_codes, {"4A", "BB", "G2"})
        self.assertTrue(cache_path.exists())

        # Second run in `cache-only` mode: ZERO fetcher calls, 100% cache hits, identical result!
        def fail_fetcher(_pairs: list[tuple[str, int | None]]) -> list[dict[str, str]]:
            raise AssertionError("Fetcher must not be called on cache hit / cache-only mode")

        ev2 = monitor.evaluate_lots(
            raw, self.common, self.q5_search, rules, empty_reg,
            vpic_mode="cache-only", vpic_cache_path=cache_path, vpic_fetcher=fail_fetcher,
        )
        self.assertEqual(ev2["vpic_cache_hits"], 4)
        self.assertEqual(ev2["vpic_fetched_count"], 0)
        self.assertEqual(ev2["excluded_by_reason"].get("body_excluded:Sportback"), 1)

    def test_graceful_degradation_on_network_error(self) -> None:
        rules = copy.deepcopy(self.q5_rules)
        rules["vin_map"].pop("G2", None)
        empty_reg = {"lots": {}, "vins": {}, "facts": {}, "excluded_cache": {"lots": {}}}

        def broken_fetcher(_pairs: list[tuple[str, int | None]]) -> list[dict[str, str]]:
            raise RuntimeError("NHTSA timeout")

        raw = {
            "status": "ok",
            "observed_at": "2026-12-26T10:00:00Z",
            "lots": [
                {"lot_id": "0-10000003", "vin": "WA1G2AFY9R2108818", "year": 2024, "horsepower": 362, "mileage_k": 20, "seller": "Geico", "seller_approved": True, "sale_doc": "Salvage (OH)", "export_ok": True, "damage": "Front end", "secondary_damage": "None", "status": "Run and Drive"},
            ],
        }
        ev = monitor.evaluate_lots(
            raw, self.common, self.q5_search, rules, empty_reg,
            vpic_mode="auto", vpic_cache_path=self.tmp / "vpic_cache.json", vpic_fetcher=broken_fetcher,
        )
        self.assertEqual(ev["passed_count"], 1)
        self.assertEqual(ev["passing"][0]["trim"], "unknown")
        self.assertTrue(any("vpic_unavailable" in w for w in ev["vpic_warnings"]))
        self.assertEqual(ev["vpic_resolutions"][0]["status"], "unavailable")

    def test_c5_vin_power_mismatch_preserves_high_rule_provenance_and_never_caches_fatal_errors(self) -> None:
        import registry as reg  # noqa: WPS433

        empty_reg = {"lots": {}, "vins": {}, "vehicle_passports": {}, "facts": {}, "excluded_cache": {"lots": {}}}

        # 1) High-confidence rule (`EA` -> Premium Plus 45 TFSI) with listing HP typo (201HP -> 40 TFSI):
        #    a) vPIC confirms Premium Plus + 45 TFSI -> provenance stays `vin_rules_high`, warning kept, mismatch cleared!
        raw_ok = {
            "status": "ok",
            "observed_at": "2026-12-28T14:00:00Z",
            "lots": [{
                "lot_id": "0-20000001", "vin": "WA1EAAFY0R2054190", "year": 2024, "horsepower": 201,
                "mileage_k": 20, "seller": "Geico", "seller_approved": True, "sale_doc": "Salvage (OH)",
                "export_ok": True, "damage": "Front end", "secondary_damage": "None", "status": "Run and Drive",
            }],
        }
        cache_confirm = self.tmp / "vpic_c5_confirm.json"
        ev_confirm = monitor.evaluate_lots(
            raw_ok, self.common, self.q5_search, self.q5_rules, empty_reg,
            vpic_mode="auto", vpic_cache_path=cache_confirm,
            vpic_fetcher=lambda _pairs: [_raw_vpic(
                Make="AUDI", Model="Q5", ModelYear="2024", Series="SUV",
                Trim="quattro Premium Plus", DriveType="AWD/All-Wheel Drive", EngineHP="261",
            )],
        )
        lot_c = ev_confirm["passing"][0]
        self.assertEqual(lot_c["_meta"]["decode_source"], "rules")
        self.assertEqual(lot_c["_meta"]["decode_confidence"], "high")
        self.assertEqual(
            reg.decode_source_to_provenance(lot_c["_meta"]["decode_source"], lot_c["_meta"]["decode_confidence"]),
            "vin_rules_high",
        )
        self.assertEqual(ev_confirm["vin_power_mismatches"], [])
        self.assertTrue(any("мощности выдачи" in w for w in lot_c["_meta"]["vin_warnings"]))
        self.assertTrue(cache_confirm.exists())

        #    b) vPIC returns fatal ErrorCode 14 -> provenance STILL `vin_rules_high` AND error is NOT cached!
        cache_err = self.tmp / "vpic_c5_err14.json"
        ev_err = monitor.evaluate_lots(
            raw_ok, self.common, self.q5_search, self.q5_rules, empty_reg,
            vpic_mode="auto", vpic_cache_path=cache_err,
            vpic_fetcher=lambda _pairs: [_raw_vpic(
                ErrorCode="0,14", Make="AUDI", Model="", ModelYear="2024", Trim="",
            )],
        )
        lot_e = ev_err["passing"][0]
        self.assertEqual(lot_e["_meta"]["decode_source"], "rules")
        self.assertEqual(lot_e["_meta"]["decode_confidence"], "high")
        self.assertEqual(
            reg.decode_source_to_provenance(lot_e["_meta"]["decode_source"], lot_e["_meta"]["decode_confidence"]),
            "vin_rules_high",
        )
        self.assertTrue(any("ErrorCode=`0,14`" in w for w in lot_e["_meta"]["vin_warnings"]))
        # Fatal NHTSA error MUST NOT be persisted to state/vpic_cache.json!
        self.assertFalse(cache_err.exists())

        #    c) vPIC disagrees with high rule (returns Premium 40 TFSI instead of Premium Plus 45 TFSI)
        #       -> does NOT silently overwrite high rule; preserves `vin_rules_high` + adds explicit divergence warning!
        cache_div = self.tmp / "vpic_c5_div.json"
        ev_div = monitor.evaluate_lots(
            raw_ok, self.common, self.q5_search, self.q5_rules, empty_reg,
            vpic_mode="auto", vpic_cache_path=cache_div,
            vpic_fetcher=lambda _pairs: [_raw_vpic(
                Make="AUDI", Model="Q5", ModelYear="2024", Series="SUV",
                Trim="quattro Premium", DriveType="AWD/All-Wheel Drive", EngineHP="201",
            )],
        )
        lot_d = ev_div["passing"][0]
        self.assertEqual(lot_d["trim"], "Premium Plus 45 TFSI")
        self.assertEqual(lot_d["_meta"]["decode_source"], "rules")
        self.assertEqual(lot_d["_meta"]["decode_confidence"], "high")
        self.assertEqual(
            reg.decode_source_to_provenance(lot_d["_meta"]["decode_source"], lot_d["_meta"]["decode_confidence"]),
            "vin_rules_high",
        )
        self.assertTrue(any("rules vs vPIC" in w for w in lot_d["_meta"]["vin_warnings"]))

        # 2) Unknown VIN + fatal ErrorCode 14: NOT cached, so a second run retries the fetcher instead of hitting stale error!
        rules_no_g2 = copy.deepcopy(self.q5_rules)
        rules_no_g2["vin_map"].pop("G2", None)
        raw_unk = {
            "status": "ok",
            "observed_at": "2026-12-28T14:05:00Z",
            "lots": [{
                "lot_id": "0-20000002", "vin": "WA1G2AFY9R2108818", "year": 2024, "horsepower": 362,
                "mileage_k": 20, "seller": "Geico", "seller_approved": True, "sale_doc": "Salvage (OH)",
                "export_ok": True, "damage": "Front end", "secondary_damage": "None", "status": "Run and Drive",
            }],
        }
        cache_unk = self.tmp / "vpic_c5_unk.json"
        fetch_calls = 0

        def flaky_fetcher(_pairs: list[tuple[str, int | None]]) -> list[dict[str, str]]:
            nonlocal fetch_calls
            fetch_calls += 1
            if fetch_calls == 1:
                return [_raw_vpic(ErrorCode="14", Make="AUDI", Model="", ModelYear="2024")]
            return [_raw_vpic(
                Make="AUDI", Model="Q5 e", ModelYear="2024", Series="SUV",
                Trim="S Line quattro Premium", DriveType="AWD/All-Wheel Drive",
                EngineHP="362", ElectrificationLevel="PHEV (Plug-in Hybrid Electric Vehicle)",
            )]

        ev_u1 = monitor.evaluate_lots(
            raw_unk, self.common, self.q5_search, rules_no_g2, empty_reg,
            vpic_mode="auto", vpic_cache_path=cache_unk, vpic_fetcher=flaky_fetcher,
        )
        self.assertEqual(ev_u1["passing"][0]["trim"], "unknown")
        self.assertFalse(cache_unk.exists())

        ev_u2 = monitor.evaluate_lots(
            raw_unk, self.common, self.q5_search, rules_no_g2, empty_reg,
            vpic_mode="auto", vpic_cache_path=cache_unk, vpic_fetcher=flaky_fetcher,
        )
        self.assertEqual(fetch_calls, 2)
        self.assertEqual(ev_u2["passing"][0]["trim"], "Premium 55 TFSI e")
        self.assertTrue(cache_unk.exists())

    def test_multi_trigger_year_and_power_mismatch_and_cache_pruning(self) -> None:
        from datetime import datetime, timezone

        empty_reg = {"lots": {}, "vins": {}, "vehicle_passports": {}, "facts": {}, "excluded_cache": {"lots": {}}}
        # Audi Q5 MY2021 `EA` (outside `EA.years: [2022..2024]`) + 201HP (40 TFSI vs rule 45 TFSI)
        raw_multi = {
            "status": "ok",
            "observed_at": "2027-01-01T14:00:00Z",
            "lots": [{
                "lot_id": "0-30000001", "vin": "WA1EAAFY0M2000001", "year": 2021, "horsepower": 201,
                "mileage_k": 20, "seller": "Geico", "seller_approved": True, "sale_doc": "Salvage (OH)",
                "export_ok": True, "damage": "Front end", "secondary_damage": "None", "status": "Run and Drive",
            }],
        }
        ev = monitor.evaluate_lots(
            raw_multi, self.common, self.q5_search, self.q5_rules, empty_reg,
            vpic_mode="auto", vpic_cache_path=self.tmp / "vpic_multi.json",
            vpic_fetcher=lambda _pairs: [_raw_vpic(
                Make="AUDI", Model="Q5", ModelYear="2021", Series="",
                Trim="quattro Progressiv", DriveType="AWD/All-Wheel Drive", EngineHP="261",
            )],
        )
        lot_m = ev["passing"][0]
        # Downgraded to unknown (Canadian trim) while preserving the HP mismatch warning!
        self.assertEqual(lot_m["trim"], "unknown")
        self.assertTrue(any("мощности выдачи" in w for w in lot_m["_meta"]["vin_warnings"]))

        # save_vpic_cache prunes expired entries (>90 days old)
        cache_p = self.tmp / "vpic_prune.json"
        vin_validator.save_vpic_cache(
            cache_p,
            {
                "schema_version": 1,
                "entries": {
                    "OLD00000:2024": {"fetched_at": "2025-01-01T00:00:00Z", "raw": _raw_vpic(Make="AUDI", Model="Q5", ModelYear="2024")},
                    "NEW00000:2024": {"fetched_at": "2027-01-01T00:00:00Z", "raw": _raw_vpic(Make="AUDI", Model="Q5", ModelYear="2024")},
                },
            },
            now=datetime(2027, 1, 1, 12, 0, tzinfo=timezone.utc),
        )
        saved = json.loads(cache_p.read_text(encoding="utf-8"))
        self.assertNotIn("OLD00000:2024", saved["entries"])
        self.assertIn("NEW00000:2024", saved["entries"])


if __name__ == "__main__":
    unittest.main()
