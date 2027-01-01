"""Unit and integration tests for Auctioneer's agent-first monitoring toolkit (SSOT registry)."""

from __future__ import annotations

import ast
import csv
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

import domain_rules  # noqa: E402
import git_sync  # noqa: E402
import mini_yaml  # noqa: E402
import monitor  # noqa: E402
import monitor_io  # noqa: E402
import registry as reg  # noqa: E402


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
        _, cls.tig21_search, cls.tig21_rules = monitor.load_configs(REPO_ROOT, "vw-tiguan-2021-2021")
        _, cls.m3_search, cls.m3_rules = monitor.load_configs(REPO_ROOT, "mazda-3-2021-2024")

    def test_mileage_confidence_table_from_common_md(self) -> None:
        params = self.q5_search["mileage_confidence"]
        expected = {
            0: 100, 50: 100, 55: 99, 60: 92, 62: 82, 64: 62,
            65: 50, 66: 37, 68: 18, 70: 7, 72: 2, 75: 0, 80: 0,
        }
        for v, exp in expected.items():
            self.assertEqual(monitor.compute_mileage_conf(v, params), exp, f"mileage {v}k")

    def test_all_historical_snapshots_structurally_valid(self) -> None:
        for csv_path in sorted((REPO_ROOT / "snapshots").glob("*/*.csv")):
            with csv_path.open("r", encoding="utf-8", newline="") as f:
                rows = list(csv.DictReader(f))
            lids = [r["lot_id"] for r in rows]
            self.assertEqual(lids, sorted(lids), f"{csv_path.name} not sorted by lot_id")
            for row in rows:
                self.assertRegex(row["lot_id"], domain_rules.LOT_ID_RE)
                self.assertRegex(row["vin"].strip().upper(), domain_rules.VIN_RE)
                self.assertGreaterEqual(int(row["mileage_k"]), 0)
                self.assertTrue(0 <= int(row["mileage_conf"]) <= 100)

    def test_vin_decoding_q5_q3_tiguan_and_power_mismatch(self) -> None:
        d = domain_rules.decode_vin("WA1EAAFY0R2054190", self.q5_rules, horsepower=261)
        self.assertTrue(d["valid"])
        self.assertEqual(d["formatted_trim"], "Premium Plus 45 TFSI")
        self.assertFalse(d["unknown_vin"])
        self.assertFalse(d["vin_power_mismatch"])

        d_mis = domain_rules.decode_vin("WA1EAAFY0R2054190", self.q5_rules, horsepower=201)
        self.assertTrue(d_mis["vin_power_mismatch"])

        # BB, E2, G2, 4A, 5A, 6A verified via NHTSA vPIC (2026-12-26)
        d_bb = domain_rules.decode_vin("WA1BBAFY5R2035022", self.q5_rules, horsepower=201)
        self.assertFalse(d_bb["unknown_vin"])
        self.assertEqual(d_bb["formatted_trim"], "Premium Plus 40 TFSI")

        d_g2 = domain_rules.decode_vin("WA1G2AFY9R2108818", self.q5_rules, horsepower=362)
        self.assertFalse(d_g2["unknown_vin"])
        self.assertEqual(d_g2["formatted_trim"], "Premium 55 TFSI e")

        for sb_vin in ("WA14AAFY3N2047305", "WA15AAFY0R2000002", "WA16AAFY8P2190293"):
            d_sb = domain_rules.decode_vin(sb_vin, self.q5_rules, horsepower=261)
            self.assertEqual(domain_rules.check_search_vehicle_filters(d_sb, self.q5_search, 2023, 15), "body_excluded:Sportback")

        d_hyb = domain_rules.decode_vin("WA1F2AFY0R2000003", self.q5_rules, horsepower=362)
        self.assertEqual(d_hyb["formatted_trim"], "Prestige 55 TFSI e")
        self.assertIsNone(domain_rules.check_search_vehicle_filters(d_hyb, self.q5_search, 2024, 15))

        d_q3 = domain_rules.decode_vin("WA1DECF32R1157505", self.q3_rules, horsepower=228)
        self.assertEqual(d_q3["formatted_trim"], "Premium 45 TFSI")

        d_tig_ok = domain_rules.decode_vin("3VV8B7AX0RM227198", self.tig_rules, horsepower=184)
        self.assertEqual(d_tig_ok["formatted_trim"], "SE R-Line Black")
        self.assertIsNone(domain_rules.check_search_vehicle_filters(d_tig_ok, self.tig_search, 2024, 14))

        d_tig_w5 = domain_rules.decode_vin("3VV5B7AX0RM000001", self.tig_rules, horsepower=184)
        self.assertFalse(d_tig_w5["unknown_vin"])
        self.assertEqual(d_tig_w5["formatted_trim"], "Wolfsburg Edition")
        self.assertEqual(d_tig_w5["drive"], "AWD")
        self.assertIsNone(domain_rules.check_search_vehicle_filters(d_tig_w5, self.tig_search, 2024, 14))

        d_tig_s1 = domain_rules.decode_vin("3VV1B7AX0NM000001", self.tig_rules, horsepower=184)
        self.assertEqual(domain_rules.check_search_vehicle_filters(d_tig_s1, self.tig_search, 2022, 20), "drive_excluded:FWD")

        d_tig_fwd = domain_rules.decode_vin("3VV3B7AX0PM000001", self.tig_rules, horsepower=184)
        self.assertEqual(domain_rules.check_search_vehicle_filters(d_tig_fwd, self.tig_search, 2023, 20), "drive_excluded:FWD")

        # VW Tiguan MY2021 (official NHTSA vPIC): pos4=4 -> SEL Premium R-Line AWD (keep),
        # pos4=2 -> ambiguous SE / SE R-Line Black / SEL AWD (keep as unknown with visual/sticker hint!),
        # pos4=3 -> FWD (exclude), pos4=0 -> S AWD (exclude)
        d_t21_selp = domain_rules.decode_vin("3VV4B7AX0MM000001", self.tig21_rules, horsepower=184)
        self.assertEqual(d_t21_selp["formatted_trim"], "SEL Premium R-Line")
        self.assertEqual(d_t21_selp["drive"], "AWD")
        self.assertIsNone(domain_rules.check_search_vehicle_filters(d_t21_selp, self.tig21_search, 2021, 30))

        d_t21_ambig = domain_rules.decode_vin("3VV2B7AX0MM000001", self.tig21_rules, horsepower=184)
        self.assertTrue(d_t21_ambig["unknown_vin"])
        self.assertEqual(d_t21_ambig["formatted_trim"], "unknown")
        self.assertEqual(d_t21_ambig["drive"], "AWD")
        self.assertTrue(any("255/40 R20" in w for w in d_t21_ambig["warnings"]))
        self.assertIsNone(domain_rules.check_search_vehicle_filters(d_t21_ambig, self.tig21_search, 2021, 30))

        d_t21_fwd = domain_rules.decode_vin("3VV3B7AX0MM000001", self.tig21_rules, horsepower=184)
        self.assertEqual(domain_rules.check_search_vehicle_filters(d_t21_fwd, self.tig21_search, 2021, 30), "drive_excluded:FWD")

        d_t21_s = domain_rules.decode_vin("3VV0B7AX0MM000001", self.tig21_rules, horsepower=184)
        self.assertEqual(domain_rules.check_search_vehicle_filters(d_t21_s, self.tig21_search, 2021, 30), "trim_excluded:S")

        d_unk = domain_rules.decode_vin("WA1ZZCF32R1157505", self.q3_rules, horsepower=228)
        self.assertTrue(d_unk["unknown_vin"])
        self.assertEqual(d_unk["formatted_trim"], "unknown")
        self.assertIsNone(domain_rules.check_search_vehicle_filters(d_unk, self.q3_search, 2024, 15))

    def test_mazda3_vin_decoding_filters_and_carbon_upgrade(self) -> None:
        # Target Hatchbacks pass (both FWD and AWD, NA and Turbo, with exact year-specific confidence & possible_trims)
        passing_cases = [
            ("JM1BPALL0M1308561", 2021, 186, "Preferred", "2.5 NA", "FWD", "high", False),
            ("JM1BPALL4N1516508", 2022, 186, "Preferred", "2.5 NA", "FWD", "medium", True),
            ("JM1BPBLL6N1515737", 2022, 186, "Preferred", "2.5 NA", "AWD", "high", False),
            ("JM1BPALM7P1613987", 2023, 186, "Preferred", "2.5 NA", "FWD", "medium", True),
            ("JM1BPALMXR1714377", 2024, 191, "Preferred", "2.5 NA", "FWD", "high", False),
            ("JM1BPBLM8R1658476", 2024, 191, "Preferred", "2.5 NA", "AWD", "medium", True),
            ("JM1BPAML0N1000001", 2022, 186, "Premium", "2.5 NA", "FWD", "high", False),
            ("JM1BPBML7N1520038", 2022, 186, "Premium", "2.5 NA", "AWD", "high", False),
            ("JM1BPBMM0P1000001", 2023, 186, "Premium", "2.5 NA", "AWD", "high", False),
            ("JM1BPBJY0M1349177", 2021, 227, "2.5 Turbo", "2.5 Turbo", "AWD", "high", False),
            ("JM1BPBYYXR1704918", 2024, 227, "2.5 Carbon Turbo", "2.5 Turbo", "AWD", "high", False),
            ("JM1BPBNY2P1610629", 2023, 227, "2.5 Turbo Premium Plus", "2.5 Turbo", "AWD", "high", False),
        ]
        for vin, yr, hp, exp_trim, exp_eng, exp_drive, exp_conf, exp_pt in passing_cases:
            d = domain_rules.decode_vin(vin, self.m3_rules, horsepower=hp)
            self.assertTrue(d["valid"], vin)
            self.assertFalse(d["unknown_vin"], vin)
            self.assertFalse(d["vin_power_mismatch"], vin)
            self.assertEqual(d["body"], "Hatchback", vin)
            self.assertEqual(d["trim"], exp_trim, vin)
            self.assertEqual(d["engine"], exp_eng, vin)
            self.assertEqual(d["drive"], exp_drive, vin)
            self.assertEqual(d["confidence"], exp_conf, vin)
            self.assertEqual(d["has_possible_trims"], exp_pt, vin)
            self.assertIsNone(domain_rules.check_search_vehicle_filters(d, self.m3_search, yr, 30), vin)

        # Manual-only Premium (AMM 2023-2024, BMM 2024) must be excluded by VIN + year
        for mt_vin, yr, hp in (
            ("JM1BPAMM0P1000001", 2023, 186),
            ("JM1BPAMM0R1000001", 2024, 191),
            ("JM1BPBMM0R1000001", 2024, 191),
        ):
            d_mt = domain_rules.decode_vin(mt_vin, self.m3_rules, horsepower=hp)
            self.assertEqual(d_mt["trim"], "Premium", mt_vin)
            self.assertEqual(d_mt["transmission"], "Manual", mt_vin)
            self.assertEqual(
                domain_rules.check_search_vehicle_filters(d_mt, self.m3_search, yr, 30),
                "transmission_excluded:Manual",
                mt_vin,
            )

        # Excluded trims (2.5 S, Select / Select Sport) and excluded Sedan (both JM1 Japan & 3MZ Mexico)
        d_25s = domain_rules.decode_vin("JM1BPBJM0P1000001", self.m3_rules, horsepower=186)
        self.assertEqual(domain_rules.check_search_vehicle_filters(d_25s, self.m3_search, 2023, 25), "trim_excluded:2.5 S")

        for sel_vin, yr, hp in (("JM1BPAKL7N1513104", 2022, 186), ("JM1BPAKM0R1721646", 2024, 191)):
            d_sel = domain_rules.decode_vin(sel_vin, self.m3_rules, horsepower=hp)
            self.assertEqual(domain_rules.check_search_vehicle_filters(d_sel, self.m3_search, yr, 30), "trim_excluded:Select")

        for sed_vin, yr, hp in (
            ("JM1BPACLXM1304291", 2021, 186),
            ("3MZBPACM6RM415453", 2024, 191),
            ("3MZBPBAY3NM313839", 2022, 227),
            ("3MZBPBEY0PM360873", 2023, 227),
        ):
            d_sed = domain_rules.decode_vin(sed_vin, self.m3_rules, horsepower=hp)
            self.assertEqual(d_sed["body"], "Sedan", sed_vin)
            self.assertEqual(domain_rules.check_search_vehicle_filters(d_sed, self.m3_search, yr, 30), "body_excluded:Sedan")

        # trim_display must not duplicate "2.5 Turbo" for Turbo trims
        self.assertEqual(reg.trim_display({"trim": "Preferred", "engine": "2.5 NA"}), "Preferred 2.5 NA")
        self.assertEqual(reg.trim_display({"trim": "2.5 Turbo", "engine": "2.5 Turbo"}), "2.5 Turbo")
        self.assertEqual(reg.trim_display({"trim": "2.5 Carbon Turbo", "engine": "2.5 Turbo"}), "2.5 Carbon Turbo")
        self.assertEqual(reg.trim_display({"trim": "2.5 Turbo Premium Plus", "engine": "2.5 Turbo"}), "2.5 Turbo Premium Plus")

        # Option A: valid 2023 FWD (ALM) initially decodes as Preferred (vin_rules_medium) and upgrades cleanly to Carbon Edition
        veh = reg.create_vehicle(
            "JM1BPALM7P1613987",
            "mazda-3-2021-2024",
            make="Mazda",
            model="3",
            year=2023,
            trim="Preferred",
            engine="2.5 NA",
            body="Hatchback",
            drive="FWD",
            observed_at="2027-01-01T20:33:18Z",
            source="vin_rules_medium",
            actor="monitor",
            lot_id="1-80830626",
        )
        res = reg.apply_vehicle_facts(
            veh,
            facts={"trim": "Carbon Edition"},
            source="triage_visual",
            actor="triage",
            observed_at="2027-01-01T21:00:00Z",
            model_rules=self.m3_rules,
            search_cfg=self.m3_search,
            lot_id="1-80830626",
            evidence="Photo 8: red leather interior (Carbon Edition)",
        )
        self.assertTrue(res["changed"])
        self.assertIn("trim", res["applied"])
        self.assertEqual(veh["vehicle"]["trim"], "Carbon Edition")

    def test_sale_doc_and_seller_matrix(self) -> None:
        self.assertEqual(domain_rules.classify_sale_doc("Salvage (OH)", self.common), "salvage")
        self.assertEqual(domain_rules.classify_sale_doc("MV-907A (NY)", self.common), "salvage")
        self.assertEqual(domain_rules.classify_sale_doc("Clear claim paid (WI)", self.common), "clean")
        self.assertEqual(domain_rules.classify_sale_doc("Junk bill of sale (CA)", self.common), "parts_only")
        self.assertEqual(domain_rules.classify_sale_doc("SM (NY)", self.common), "unverified")

        ev = monitor.evaluate_seller("Progressive Casualty Insurance", True, "clean", self.common)
        self.assertEqual(ev["decision"], "keep")
        self.assertIn("check_doc", ev["flags"])

        self.assertEqual(monitor.evaluate_seller("No information", True, "salvage", self.common)["seller_status"], "likely_insurance")
        self.assertEqual(monitor.evaluate_seller("No information", None, "salvage", self.common)["decision"], "needs_detail")
        self.assertEqual(monitor.evaluate_seller("No information", False, "salvage", self.common)["decision"], "exclude")
        self.assertEqual(monitor.evaluate_seller("No information", True, "clean", self.common)["decision"], "exclude")
        self.assertEqual(monitor.evaluate_seller("Progressive Casualty Insurance", False, "salvage", self.common)["decision"], "exclude")
        self.assertEqual(monitor.evaluate_seller("ABC Motors Auto Sales", True, "salvage", self.common)["decision"], "exclude")
        self.assertEqual(monitor.evaluate_seller("---", None, "salvage", self.common)["decision"], "needs_detail")

    def test_sale_doc_full_jurisdiction_allowlist_and_seller_matrix(self) -> None:
        # Full state/province names, multi-word, and mixed case (real bid.cars strings)
        for sd in (
            "SC (California)",
            "SC (Missouri)",
            "ST (Colorado)",
            "ST (New Hampshire)",
            "SC (New york)",
            "ST (South dakota)",
            "SC (Ontario)",
            "SC (Puerto Rico)",
            "ST (British Columbia)",
            "SC (Newfoundland and Labrador)",
        ):
            with self.subTest(sale_doc=sd):
                self.assertEqual(domain_rules.classify_sale_doc(sd, self.common), "salvage")

        for sd in (
            "CT (Arizona)",
            "CT (District of Columbia)",
            "CT (West Virginia)",
            "CT (Washington D.C.)",
            "CT (OK)",
        ):
            with self.subTest(sale_doc=sd):
                self.assertEqual(domain_rules.classify_sale_doc(sd, self.common), "clean")

        for sd in (
            "SM (New York)",
            "PS (Colorado)",
            "BS (Washington)",
        ):
            with self.subTest(sale_doc=sd):
                self.assertEqual(domain_rules.classify_sale_doc(sd, self.common), "unverified")

        # Real composite strings with non-trailing parentheses
        for sd in (
            "Regular (South dakota) - salvage",
            "Salvage (Massachusetts) - repairable-collision",
        ):
            with self.subTest(sale_doc=sd):
                self.assertEqual(domain_rules.classify_sale_doc(sd, self.common), "salvage")

        # Guard against naive paren stripping: never strip non-jurisdiction notes or parts_only markers
        for sd in (
            "Clear (Parts Only)",
            "Clean (Non-Repairable)",
            "Clear (Junk)",
            "Clear (Parts Only) (CA)",
        ):
            with self.subTest(sale_doc=sd):
                self.assertEqual(domain_rules.classify_sale_doc(sd, self.common), "parts_only")

        for sd in (
            "CT (Unknown Status)",
            "ST (Arbitrary Note)",
            "CT (ZZ)",
        ):
            with self.subTest(sale_doc=sd):
                self.assertEqual(domain_rules.classify_sale_doc(sd, self.common), "unverified")

        # Seller evaluation combined with full-state sale_doc classification
        ct_az_cls = domain_rules.classify_sale_doc("CT (Arizona)", self.common)
        ev_no_info_ct = monitor.evaluate_seller("No information", True, ct_az_cls, self.common)
        self.assertEqual(ev_no_info_ct["decision"], "exclude")
        self.assertEqual(ev_no_info_ct["exclude_reason"], "seller_no_info_clean_title")

        ev_ins_ct = monitor.evaluate_seller("Insurance Company", True, ct_az_cls, self.common)
        self.assertEqual(ev_ins_ct["decision"], "keep")
        self.assertIn("check_doc", ev_ins_ct["flags"])
        self.assertNotIn("doc_unverified", ev_ins_ct["flags"])

        sc_ca_cls = domain_rules.classify_sale_doc("SC (California)", self.common)
        ev_geico_sc = monitor.evaluate_seller("Geico", True, sc_ca_cls, self.common)
        self.assertEqual(ev_geico_sc["decision"], "keep")
        self.assertEqual(ev_geico_sc["flags"], [])

    def test_damage_exclusions_primary_and_secondary(self) -> None:
        self.assertTrue(domain_rules.check_damage_exclusions("Collision", "Front end", "Water/Flood", self.common, self.q5_search)[0])
        self.assertTrue(domain_rules.check_damage_exclusions("Rollover", "Front end", None, self.common, self.q5_search)[0])
        self.assertFalse(domain_rules.check_damage_exclusions("Collision", "Front end", "Rear", self.common, self.q5_search)[0])


class TestMileageParser(unittest.TestCase):
    def test_parse_mileage_matrix_and_bidcars_fixtures(self) -> None:
        cases: list[tuple[str, tuple[int | None, float | None, str | None], int | None]] = [
            # Real bid.cars detail & search strings (including archived test_extract.mjs fixtures)
            ("45 779 mi (73 674 km)", (45779, None, None), 46),
            ("45\u00a0779 mi (73\u00a0674 km)", (45779, None, None), 46),
            ("56 326 mi (90 648 km)", (56326, None, None), 56),
            ("56 326 mi (90 648 km) Actual", (56326, None, "Actual"), 56),
            ("45,779 mi (74k km)", (45779, None, None), 46),
            ("45 779 mi (74k km)", (45779, None, None), 46),
            ("75,000 mi (120k km)", (75000, None, None), 75),
            ("650 miles (1k km)", (650, None, None), 1),
            ("999 mi (1.6k km)", (999, None, None), 1),
            ("46k miles (74k km)", (None, 46.0, None), 46),
            ("56k miles (91k km)", (None, 56.0, None), 56),
            ("20k miles (32k km)", (None, 20.0, None), 20),
            ("46k mi (74k km)", (None, 46.0, None), 46),
            ("74k km / 46k mi", (None, 46.0, None), 46),
            ("74k km / 46,120 mi", (46120, None, None), 46),
            ("1 200 mi", (1200, None, None), 1),
            ("47,120 mi Actual", (47120, None, "Actual"), 47),
            ("500 mi Actual", (500, None, "Actual"), 1),
            ("500 Actual", (500, None, "Actual"), 1),
            ("0 mi Actual", (0, None, "Actual"), 0),
            ("45 779", (45779, None, None), 46),
            ("47k", (None, 47.0, None), 47),
            ("47.4k", (None, 47.4, None), 47),
            ("47", (None, 47.0, None), 47),
            ("47.4", (None, 47.4, None), 47),
            ("75000", (75000, None, None), 75),
            # Pure kilometers must NEVER be accepted as miles
            ("74k km", (None, None, None), None),
            ("73 674 km", (None, None, None), None),
            ("73,674 km Actual", (None, None, "Actual"), None),
            ("73674km", (None, None, None), None),
            ("120 kilometers", (None, None, None), None),
            ("74k kilometers", (None, None, None), None),
            # Additional odometer statuses & decimals
            ("15.4k mi Actual", (None, 15.4, "Actual"), 15),
            ("12 345 mi Not Actual", (12345, None, "Not Actual"), 12),
            ("5 000 mi Exempt", (5000, None, "Exempt"), 5),
            ("45,779 mi Exceeds Mechanical Limits", (45779, None, "Exceeds Mechanical Limits"), 46),
        ]
        for raw_text, expected_tuple, expected_k in cases:
            with self.subTest(raw=raw_text):
                parsed = monitor_io._parse_mileage_str(raw_text)
                self.assertEqual(parsed, expected_tuple)
                odo_mi, mk, _status = parsed
                # Contract: at most one numeric slot is populated
                self.assertFalse(odo_mi is not None and mk is not None)
                self.assertEqual(monitor.normalize_mileage_k(odo_mi, mk), expected_k)

    def test_parse_mileage_empty_na_and_numeric_inputs(self) -> None:
        for empty in (None, "", "-", "—", "---", "N/A", "n/a", True):
            with self.subTest(val=empty):
                self.assertEqual(monitor_io._parse_mileage_str(empty), (None, None, None))
        self.assertEqual(monitor_io._parse_mileage_str(45779), (45779, None, None))
        self.assertEqual(monitor_io._parse_mileage_str(1000), (1000, None, None))
        self.assertEqual(monitor_io._parse_mileage_str(46), (None, 46.0, None))
        self.assertEqual(monitor_io._parse_mileage_str(47.4), (None, 47.4, None))
        self.assertEqual(monitor_io._parse_mileage_str(0), (None, 0.0, None))

    def test_load_raw_details_input_preserves_odometer_mi_and_mileage_k(self) -> None:
        tmp = Path(tempfile.mkdtemp(prefix="auctioneer-odo-"))
        self.addCleanup(lambda: shutil.rmtree(tmp, ignore_errors=True))

        det_tsv = tmp / "details.tsv"
        det_tsv.write_text(
            "lot_id\tvin\todometer\tsecondary_damage\n"
            "1-80000001\tWA1CAAFY5R2000901\t44 600 mi (71 777 km) Actual\tNone\n"
            "1-80000002\tWA1CAAFY7R2000902\t44.4k mi Not Actual\tNone\n",
            encoding="utf-8",
        )
        loaded_tsv = monitor_io.load_raw_details_input(det_tsv)
        l1, l2 = loaded_tsv["lots"]
        self.assertEqual(l1.get("odometer_mi"), 44600)
        self.assertIsNone(l1.get("mileage_k"))
        self.assertEqual(l1.get("odometer_status"), "Actual")
        self.assertIsNone(l2.get("odometer_mi"))
        self.assertEqual(l2.get("mileage_k"), 44.4)
        self.assertEqual(l2.get("odometer_status"), "Not Actual")

        det_json = tmp / "details.json"
        det_json.write_text(
            json.dumps({
                "schema_version": 1,
                "observed_at": "2026-12-27T21:00:00Z",
                "lots": [
                    {"lot_id": "1-80000001", "status": "ok", "odometer": "44\u00a0600 mi (71\u00a0777 km) Actual"},
                    {"lot_id": "1-80000002", "status": "ok", "odometer": "45k miles (72k km) Exempt"},
                ],
            }),
            encoding="utf-8",
        )
        loaded_json = monitor_io.load_raw_details_input(det_json)
        j1, j2 = loaded_json["lots"]
        self.assertEqual(j1.get("odometer_mi"), 44600)
        self.assertIsNone(j1.get("mileage_k"))
        self.assertEqual(j1.get("odometer_status"), "Actual")
        self.assertIsNone(j2.get("odometer_mi"))
        self.assertEqual(j2.get("mileage_k"), 45.0)
        self.assertEqual(j2.get("odometer_status"), "Exempt")


class TestEndToEndPipeline(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="auctioneer-test-"))
        for sub in ("rules", "searches", "templates"):
            shutil.copytree(REPO_ROOT / sub, self.tmp / sub)
        for sf in (self.tmp / "searches").glob("*.yaml"):
            sf.write_text(
                re.sub(r"(?m)^status:\s+\S+", "status: active", sf.read_text(encoding="utf-8")),
                encoding="utf-8",
                newline="\n",
            )
        (self.tmp / "snapshots" / "audi-q5-2021-2024").mkdir(parents=True)
        prev_csv = self.tmp / "snapshots" / "audi-q5-2021-2024" / "2026-12-22T0706Z.csv"
        prev_csv.write_text(
            "lot_id,auction,year,trim,vin,mileage_k,mileage_conf,seller,seller_status,sale_doc,export_ok,location,damage,status,est_min_usd,est_max_usd,auction_start_gmt,current_bid_usd,buy_now_usd,url\n"
            "0-46616776,IAAI,2024,Premium Plus 45 TFSI,WA1EAAFY0R2054190,15,100,Arbella Insurance Company,insurer,Salvage (MA),yes,Boston South (MA),Collision | Left front,Run and Drive,12740,19430,2026-12-23 14:30,0,,https://bid.cars/en/lot/0-46616776/2024-Audi-Q5-WA1EAAFY0R2054190\n"
            "0-46473155,IAAI,2021,Premium Plus 45 TFSI,WA1BAAFY6M2096293,35,100,State Farm Group Insurance,insurer,Salvage (MO),yes,St. Louis (IL),Collision | Right front,Run and Drive,10350,14160,2026-12-22 15:30,3650,,https://bid.cars/en/lot/0-46473155/2021-Audi-Q5-WA1BAAFY6M2096293\n",
            encoding="utf-8",
            newline="\n",
        )

        # Seed existing SSOT registry cards:
        # 1) 0-46616776 (watching), 2) 0-46473155 (upcoming, will disappear), 3) 1-70783406 (rejected -> VIN relists as 1-99999999)
        for vin, lid, yr, tr, dec, reas in [
            ("WA1EAAFY0R2054190", "0-46616776", 2024, "Premium Plus", "watching", None),
            ("WA1BAAFY6M2096293", "0-46473155", 2021, "Premium Plus", "new", None),
            ("WA1GAAFY1R2000111", "1-70783406", 2024, "Premium", "rejected", "heavy damage"),
        ]:
            v = {
                "schema_version": 3, "entity": "vehicle", "vin": vin, "line": "audi-q5-2021-2024",
                "vehicle": {"make": "Audi", "model": "Q5", "year": yr, "manufacture_year": None, "manufacture_date_raw": None, "trim": tr, "engine": "45 TFSI", "body": "SUV", "drive": "AWD", "confirmed_packages": [], "window_sticker_source": None, "first_seen_at": "2026-12-22T07:06:00Z"},
                "provenance": {},
                "external_history_rounds": [],
            }
            l = {
                "schema_version": 3, "entity": "lot", "lot_id": lid, "vin": vin, "line": "audi-q5-2021-2024",
                "platform": "IAAI" if lid.startswith("0-") else "Copart", "url": f"https://bid.cars/en/lot/{lid}",
                "first_seen_at": "2026-12-22T07:06:00Z", "last_seen_at": "2026-12-22T07:06:00Z",
                "first_snapshot": "snapshots/audi-q5-2021-2024/2026-12-22T0706Z.csv",
                "auction_state": "upcoming", "decision": dec, "decision_reason": reas, "decision_at": None,
                "v_limit_usd": None, "counteroffer_usd": None,
                "listing": {"mileage_k": 15, "mileage_conf": 100, "odometer_status": "Actual", "seller": "Arbella Insurance Company", "seller_approved": True, "seller_status": "insurer", "sale_doc": "Salvage (MA)", "export_ok": True, "location": "Boston (MA)", "damage": "Front end", "secondary_damage": "None", "secondary_checked": True, "vehicle_status": "Run and Drive", "airbags": "Intact", "keys": "Present", "est_min_usd": 12000, "est_max_usd": 18000, "auction_start_gmt": "2026-12-23 14:30", "current_bid_usd": 0, "buy_now_usd": None, "open_questions": []},
                "media": {"thumb_url": "https://vis.iaai.com/resizer?imageKeys=test&width=400&height=300", "thumb_fallback_url": "https://vinscan.ge/api/img/test.webp?src=x&w=400", "source": "vinscan", "resolved_at": "2026-12-22T07:06:00Z"} if lid == "0-46616776" else None,
                "history": None, "repair": None, "value": None,
            }
            reg.save_vehicle_card(self.tmp, v, [l])
            reg.save_lot_card(self.tmp, l, v, sibling_lots=[l])

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_suspended_search_blocked_unless_override(self) -> None:
        q5 = self.tmp / "searches" / "audi-q5-2021-2024.yaml"
        q5.write_text(q5.read_text(encoding="utf-8").replace("status: active", "status: suspended"), encoding="utf-8", newline="\n")
        p = self.tmp / "raw_ok.json"
        p.write_text(json.dumps({"schema_version": 1, "status": "ok", "search_url": "x", "observed_at": "2026-12-22T22:00:00Z", "counter_after": 0, "lots": []}), encoding="utf-8")
        self.assertEqual(monitor.main(["--repo-root", str(self.tmp), "plan", "--search", "audi-q5-2021-2024", "--raw", str(p)]), monitor.EXIT_ERROR)
        self.assertEqual(monitor.main(["--repo-root", str(self.tmp), "plan", "--search", "audi-q5-2021-2024", "--raw", str(p), "--allow-suspended"]), 0)

    def test_exit_codes_blocked_incomplete_layout(self) -> None:
        for status, exp_code in [("blocked", 3), ("incomplete", 2), ("layout_error", 4)]:
            p = self.tmp / f"raw_{status}.json"
            p.write_text(json.dumps({"schema_version": 1, "status": status, "search_url": "x", "observed_at": "2026-12-22T22:00:00Z", "lots": []}), encoding="utf-8")
            rc = monitor.main(["--repo-root", str(self.tmp), "plan", "--search", "audi-q5-2021-2024", "--raw", str(p)])
            self.assertEqual(rc, exp_code)

    def test_two_phase_plan_build_publish_relist_and_excluded_cache(self) -> None:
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
                # 1) Existing watching lot -> updates listing, preserves decision=watching
                {
                    "lot_id": "0-46616776", "vin": "WA1EAAFY0R2054190", "year": 2024, "horsepower": 261,
                    "odometer_mi": 15200, "seller": "Arbella Insurance Company", "seller_approved": True,
                    "sale_doc": "Salvage (MA)", "export_ok": True, "location": "Boston South (MA)",
                    "loss_type": "Collision", "damage": "Left front", "status": "Run and Drive",
                    "est_min_usd": 12740, "est_max_usd": 19430, "auction_start_gmt": "2026-12-29 14:30",
                    "current_bid_usd": 1500, "buy_now_usd": 16500, "sale_status": "upcoming",
                },
                # 2) Relist of VIN whose previous lot 1-70783406 was rejected -> creates new lot linked to SAME VIN + flags relist!
                {
                    "lot_id": "1-99999999", "vin": "WA1GAAFY1R2000111", "year": 2024, "horsepower": 261,
                    "mileage_k": 16, "seller": "Geico", "seller_approved": True,
                    "sale_doc": "Salvage (OH)", "export_ok": True, "location": "Cleveland (OH)",
                    "damage": "Front end", "secondary_damage": "None", "status": "Run and Drive",
                    "auction_start_gmt": "2026-12-28 15:00", "current_bid_usd": 0, "sale_status": "upcoming",
                },
                # 3) Brand-new lot with seller: --- -> detail confirms insurer + clean secondary damage
                {
                    "lot_id": "1-88888888", "vin": "WA1GAAFY2R2000222", "year": 2024, "horsepower": 261,
                    "odometer_mi": 24600, "seller": "---", "seller_approved": None,
                    "sale_doc": "SC (NC)", "export_ok": True, "location": "Raleigh (NC)",
                    "damage": "Front end", "status": "Run and Drive", "est_min_usd": 12000, "est_max_usd": 18000,
                    "auction_start_gmt": "2026-12-22 15:00", "current_bid_usd": 4500, "sale_status": "live",
                },
                # 4) Detail reveals HIDDEN Secondary Damage: Flood -> excluded and cached in excluded_lots.json!
                {
                    "lot_id": "1-77777777", "vin": "WA1EAAFY3R2000333", "year": 2024, "horsepower": 261,
                    "mileage_k": 18, "seller": "---", "seller_approved": None,
                    "sale_doc": "Salvage (FL)", "export_ok": True, "location": "Miami (FL)",
                    "damage": "Front end", "status": "Run and Drive",
                    "auction_start_gmt": "2026-12-28 15:00", "current_bid_usd": 0, "sale_status": "upcoming",
                },
                # 5) Detail reveals dealer -> excluded and cached in excluded_lots.json!
                {
                    "lot_id": "1-66666666", "vin": "WA1EAAFY4R2000444", "year": 2024, "horsepower": 261,
                    "mileage_k": 20, "seller": "---", "seller_approved": None,
                    "sale_doc": "Salvage (TX)", "export_ok": True, "location": "Dallas (TX)",
                    "damage": "Rear", "status": "Run and Drive",
                    "auction_start_gmt": "2026-12-28 15:00", "current_bid_usd": 0, "sale_status": "upcoming",
                },
            ],
        }
        raw_path.write_text(json.dumps(raw_payload), encoding="utf-8")

        plan_out = self.tmp / "plan.json"
        self.assertEqual(monitor.main(["--repo-root", str(self.tmp), "plan", "--search", "audi-q5-2021-2024", "--raw", str(raw_path), "--out", str(plan_out)]), 0)
        plan = json.loads(plan_out.read_text(encoding="utf-8"))
        self.assertEqual([d["lot_id"] for d in plan["detail_urls"]], ["1-66666666", "1-77777777", "1-88888888"])
        self.assertEqual(len(plan["relisted_lots"]), 1)
        self.assertEqual(plan["relisted_lots"][0]["lot_id"], "1-99999999")
        self.assertEqual(plan["relisted_lots"][0]["previous_lots"][0]["decision"], "rejected")

        details_path = self.tmp / "details.json"
        details_path.write_text(json.dumps({
            "schema_version": 1, "observed_at": "2026-12-22T22:02:00Z",
            "lots": [
                {"lot_id": "1-88888888", "status": "ok", "vin": "WA1GAAFY2R2000222", "seller": "Insurance Company", "seller_approved": True, "sale_doc": "SC (NC)", "export_ok": True, "primary_damage": "Front end", "secondary_damage": "Side", "airbags": "Intact", "keys": "Present"},
                {"lot_id": "1-77777777", "status": "ok", "vin": "WA1EAAFY3R2000333", "seller": "Geico", "seller_approved": True, "sale_doc": "Salvage (FL)", "export_ok": True, "primary_damage": "Front end", "secondary_damage": "Water/Flood"},
                {"lot_id": "1-66666666", "status": "ok", "vin": "WA1EAAFY4R2000444", "seller": "Lone Star Motors", "seller_approved": False, "sale_doc": "Salvage (TX)", "export_ok": True, "primary_damage": "Rear", "secondary_damage": "None"},
            ],
        }), encoding="utf-8")

        build_out = self.tmp / "build.json"
        self.assertEqual(monitor.main([
            "--repo-root", str(self.tmp), "build", "--search", "audi-q5-2021-2024",
            "--raw", str(raw_path), "--details", str(details_path),
            "--write-snapshot", "--update-cache", "--out", str(build_out),
        ]), 0)
        rep = json.loads(build_out.read_text(encoding="utf-8"))
        self.assertEqual(rep["excluded_by_reason"]["damage_secondary:water"], 1)
        self.assertEqual(rep["excluded_by_reason"]["seller_non_insurer:motors"], 1)
        self.assertEqual(rep["new_lots_count"], 2)  # 1-88888888 + relist 1-99999999
        self.assertEqual([d["lot_id"] for d in rep["diff"]["disappeared_lots"]], ["0-46473155"])

        # Publish writes snapshot, excluded cache, registry/vehicles + registry/lots (NO BOARD.md, NO disappeared mutation)
        self.assertEqual(monitor.main(["--repo-root", str(self.tmp), "publish", "--report", str(build_out)]), 0)

        lots_after = reg.load_all_lots(self.tmp)
        vehicles_after = reg.load_all_vehicles(self.tmp)
        self.assertEqual(lots_after["0-46616776"]["decision"], "watching")  # preserved!
        self.assertEqual(lots_after["0-46616776"]["media"]["thumb_url"], "https://vis.iaai.com/resizer?imageKeys=test&width=400&height=300")  # preserved!
        self.assertEqual(lots_after["0-46616776"]["media"]["thumb_fallback_url"], "https://vinscan.ge/api/img/test.webp?src=x&w=400")  # preserved!
        self.assertNotIn("thumb_url", lots_after["0-46616776"]["listing"])
        # MONITOR never mutates auction_state of absent lots (remains upcoming for HISTORY to resolve)
        self.assertEqual(lots_after["0-46473155"]["auction_state"], "upcoming")
        self.assertIn("1-88888888", lots_after)
        self.assertIn("1-99999999", lots_after)
        self.assertNotIn("desire", lots_after["1-88888888"])  # pure derived projection (omitted from YAML)!
        sc_cfg = reg.load_scoring_config(self.tmp)
        self.assertIsNotNone(reg.compute_lot_desire(vehicles_after["WA1GAAFY2R2000222"], lots_after["1-88888888"], sc_cfg))
        self.assertIn("WA1GAAFY2R2000222", vehicles_after)
        # Relist VIN card links BOTH 1-70783406 and 1-99999999
        relist_v_text = (self.tmp / "registry" / "vehicles" / "audi-q5-2021-2024" / "WA1GAAFY1R2000111.md").read_text(encoding="utf-8")
        self.assertIn("1-70783406", relist_v_text)
        self.assertIn("1-99999999", relist_v_text)
        self.assertFalse((self.tmp / "BOARD.md").exists())
        self.assertEqual(reg.main(["--repo-root", str(self.tmp), "audit"]), 0)

        # Re-run `plan` on exact same raw -> 0 detail URLs (passing cached in registry/lots/, excluded in state/excluded_lots.json)!
        plan2_out = self.tmp / "plan2.json"
        self.assertEqual(monitor.main(["--repo-root", str(self.tmp), "plan", "--search", "audi-q5-2021-2024", "--raw", str(raw_path), "--out", str(plan2_out)]), 0)
        plan2 = json.loads(plan2_out.read_text(encoding="utf-8"))
        self.assertEqual(plan2["detail_urls"], [])

    def test_tsv_no_js_pipeline_and_normalizers(self) -> None:
        bad_tsv = self.tmp / "bad.tsv"
        bad_tsv.write_text(
            "lot_id\tvin\tmileage\tseller\tseller_approved\tsale_doc\texport_ok\tdamage\tstatus\tauction_start\n"
            "1-81111111\tWA1GAAFY5R2000555\t15.4k mi Actual\tGeico\tyes\tSalvage (OH)\tyes\tFront end\tRun and Drive\t2026-12-23 16:00 GMT+1\n",
            encoding="utf-8",
        )
        self.assertEqual(monitor.main(["--repo-root", str(self.tmp), "plan", "--search", "audi-q5-2021-2024", "--raw", str(bad_tsv)]), monitor.EXIT_INCOMPLETE)

        raw_tsv = self.tmp / "raw.tsv"
        raw_tsv.write_text(
            "# all=2 observed_at=2026-12-22T22:10:00Z\n"
            "lot_id\tvin\thp\tmileage\tseller\tseller_approved\tsale_doc\texport_ok\tlocation\tdamage\tstatus\test\tauction_start\tbid\tbuy_now\tsale_status\n"
            "1-81111111\tWA1GAAFY5R2000555\t261HP\t15,600 mi Actual\t---\t?\tSalvage (OH)\tyes\tCleveland (OH)\tFront end\tRun and Drive\t$11,200 - $16,400\t2026-12-23 16:00 GMT+1\t$500\t$14,500\tupcoming\n"
            "0-46616776\tWA1EAAFY0R2054190\t261HP\t15k\tArbella Insurance Company\tyes\tSalvage (MA)\tyes\tBoston South (MA)\tCollision | Left front\tRun and Drive\t$12,740 – $19,430\tDec 23, 2026 14:30 GMT\t$0\t\tupcoming\n",
            encoding="utf-8",
        )
        det_tsv = self.tmp / "details.tsv"
        det_tsv.write_text(
            "lot_id\tvin\tseller\tseller_approved\tsale_doc\texport_ok\tprimary_damage\tsecondary_damage\tvehicle_status\tairbags\tkeys\n"
            "1-81111111\tWA1GAAFY5R2000555\tInsurance Company\tyes\tSalvage (OH)\tyes\tFront end\tNone\tRun and Drive\tIntact\tPresent\n",
            encoding="utf-8",
        )
        build_out = self.tmp / "tsv_build.json"
        self.assertEqual(monitor.main([
            "--repo-root", str(self.tmp), "build", "--search", "audi-q5-2021-2024",
            "--raw", str(raw_tsv), "--details", str(det_tsv), "--write-snapshot", "--out", str(build_out),
        ]), 0)
        rep = json.loads(build_out.read_text(encoding="utf-8"))
        lot = rep["new_lots"][0]
        self.assertEqual(lot["year"], 2024)
        self.assertEqual(lot["mileage_k"], 16)
        self.assertEqual(lot["auction_start_gmt"], "2026-12-23 15:00")

    def test_tsv_bidcars_raw_dates_without_year_sale_status_all_zero_and_bare_details_list(self) -> None:
        from datetime import datetime, timezone

        ref_dec = datetime(2026, 12, 26, 20, 0, tzinfo=timezone.utc)
        self.assertEqual(monitor_io.normalize_auction_start_gmt("Mon 28 Dec, 18:30 GMT+4", ref_dt=ref_dec), "2026-12-28 14:30")
        self.assertEqual(monitor_io.normalize_auction_start_gmt("Fri 02 Jan, 18:30 GMT+4", ref_dt=ref_dec), "2027-01-02 14:30")
        self.assertEqual(monitor_io.normalize_auction_start_gmt("Dec 28, 18:30 GMT+4", ref_dt=ref_dec), "2026-12-28 14:30")
        self.assertEqual(monitor_io.normalize_auction_start_gmt("Wed 23 Dec 2026, 16:00 GMT+1", ref_dt=ref_dec), "2026-12-23 15:00")

        self.assertEqual(monitor_io.normalize_sale_status("Opened auction"), "upcoming")
        self.assertEqual(monitor_io.normalize_sale_status("Pre-bid"), "upcoming")
        self.assertEqual(monitor_io.normalize_sale_status("On approval"), "on_approval")
        self.assertEqual(monitor_io.normalize_sale_status("Not sold"), "ended")
        self.assertEqual(monitor_io.normalize_sale_status("Live now"), "live")
        self.assertEqual(monitor_io.normalize_sale_status("Sold"), "sold")
        self.assertEqual(monitor_io.normalize_sale_status("Archived"), "archived")

        # Raw TSV with bid.cars UI date (no year) + "Opened auction" status
        raw_ui = self.tmp / "raw_ui.tsv"
        raw_ui.write_text(
            "# all=1 observed_at=2026-12-26T20:00:00Z\n"
            "lot_id\tvin\thp\tmileage\tseller\tseller_approved\tsale_doc\texport_ok\tlocation\tdamage\tstatus\test\tauction_start\tbid\tbuy_now\tsale_status\n"
            "0-46616776\tWA1EAAFY0R2054190\t261HP\t15k\tArbella Insurance Company\tyes\tSalvage (MA)\tyes\tBoston South (MA)\tCollision | Left front\tRun and Drive\t$12,740 – $19,430\tMon 28 Dec, 18:30 GMT+4\t$0\t\tOpened auction\n",
            encoding="utf-8",
        )
        loaded_ui = monitor_io.load_raw_search_input(raw_ui)
        self.assertEqual(loaded_ui["lots"][0]["auction_start_gmt"], "2026-12-28 14:30")
        self.assertEqual(loaded_ui["lots"][0]["sale_status"], "upcoming")

        # Empty All (0) TSV validates cleanly with EXIT_OK
        empty_tsv = self.tmp / "empty.tsv"
        empty_tsv.write_text(
            "# all=0 observed_at=2026-12-26T20:00:00Z\n"
            "lot_id\tvin\thp\tmileage\tseller\tseller_approved\tsale_doc\texport_ok\tlocation\tdamage\tstatus\test\tauction_start\tbid\tbuy_now\tsale_status\turl\n",
            encoding="utf-8",
        )
        loaded_empty = monitor_io.load_raw_search_input(empty_tsv)
        code, err = monitor_io.validate_raw_search(loaded_empty)
        self.assertEqual(code, monitor.EXIT_OK, err)
        self.assertEqual(loaded_empty["lots"], [])

        # Bare JSON list for details is wrapped safely without AttributeError
        bare_det = self.tmp / "bare_details.json"
        bare_det.write_text(json.dumps([{"lot_id": "1-81111111", "status": "ok", "seller": "Geico", "seller_approved": True}]), encoding="utf-8")
        loaded_det = monitor_io.load_raw_details_input(bare_det)
        self.assertEqual(len(loaded_det["lots"]), 1)
        self.assertEqual(loaded_det["lots"][0]["lot_id"], "1-81111111")

    def test_mode_a_no_info_uncertain_badge_and_tsv_layout_error_guards(self) -> None:
        # 1) No information + seller_approved=? goes to detail_urls instead of silent exclusion
        raw_tsv = self.tmp / "raw_noinfo.tsv"
        raw_tsv.write_text(
            "# all=1 observed_at=2026-12-26T20:00:00Z\n"
            "lot_id\tvin\thp\tmileage\tseller\tseller_approved\tsale_doc\texport_ok\tlocation\tdamage\tstatus\test\tauction_start\tbid\tbuy_now\tsale_status\n"
            "1-82222222\tWA1GAAFY5R2000777\t261HP\t18,000 mi Actual\tNo information\t?\tSalvage (OH)\tyes\tCleveland (OH)\tFront end\tRun and Drive\t$11,000 - $15,000\tMon 28 Dec, 18:30 GMT+4\t$500\t\tOpened auction\n",
            encoding="utf-8",
        )
        plan_out = self.tmp / "plan_noinfo.json"
        self.assertEqual(
            monitor.main(["--repo-root", str(self.tmp), "plan", "--search", "audi-q5-2021-2024", "--raw", str(raw_tsv), "--out", str(plan_out)]),
            0,
        )
        plan = json.loads(plan_out.read_text(encoding="utf-8"))
        self.assertEqual(len(plan["detail_urls"]), 1)
        self.assertEqual(plan["detail_urls"][0]["lot_id"], "1-82222222")
        self.assertIn("seller_missing_or_unverified", plan["detail_urls"][0]["reasons"])

        det_tsv = self.tmp / "det_noinfo.tsv"
        det_tsv.write_text(
            "lot_id\tvin\tseller\tseller_approved\tsale_doc\texport_ok\tprimary_damage\tsecondary_damage\tvehicle_status\tairbags\tkeys\n"
            "1-82222222\tWA1GAAFY5R2000777\tNo information\tyes\tSalvage (OH)\tyes\tFront end\tNone\tRun and Drive\tIntact\tPresent\n",
            encoding="utf-8",
        )
        build_out = self.tmp / "build_noinfo.json"
        self.assertEqual(
            monitor.main([
                "--repo-root", str(self.tmp), "build", "--search", "audi-q5-2021-2024",
                "--raw", str(raw_tsv), "--details", str(det_tsv), "--out", str(build_out),
            ]),
            0,
        )
        rep = json.loads(build_out.read_text(encoding="utf-8"))
        self.assertEqual(rep["passed_count"], 1)
        self.assertEqual(rep["passing"][0]["seller_status"], "likely_insurance")

        # 2) Spaces instead of tabs -> missing required header columns -> EXIT_LAYOUT (4)
        spaces_tsv = self.tmp / "spaces.tsv"
        spaces_tsv.write_text(
            "# all=1 observed_at=2026-12-26T20:00:00Z\n"
            "lot_id vin hp mileage seller seller_approved sale_doc\n"
            "1-82222222 WA1GAAFY5R2000777 261HP 18k Geico yes Salvage\n",
            encoding="utf-8",
        )
        self.assertEqual(
            monitor.main(["--repo-root", str(self.tmp), "plan", "--search", "audi-q5-2021-2024", "--raw", str(spaces_tsv)]),
            monitor.EXIT_LAYOUT,
        )

        # 3) Shifted/broken VINs (>40%) -> EXIT_LAYOUT (4) instead of writing an empty snapshot
        bad_vin_tsv = self.tmp / "bad_vin.tsv"
        bad_vin_tsv.write_text(
            "# all=2 observed_at=2026-12-26T20:00:00Z\n"
            "lot_id\tvin\tmileage\tseller\tseller_approved\tsale_doc\n"
            "1-82222221\t261HP\t18k\tGeico\tyes\tSalvage (OH)\n"
            "1-82222222\t261HP\t20k\tGeico\tyes\tSalvage (OH)\n",
            encoding="utf-8",
        )
        self.assertEqual(
            monitor.main(["--repo-root", str(self.tmp), "plan", "--search", "audi-q5-2021-2024", "--raw", str(bad_vin_tsv)]),
            monitor.EXIT_LAYOUT,
        )

        # 4) Shifted/invalid lot_ids (>40%) -> EXIT_LAYOUT (4)
        bad_id_tsv = self.tmp / "bad_id.tsv"
        bad_id_tsv.write_text(
            "# all=2 observed_at=2026-12-26T20:00:00Z\n"
            "lot_id\tvin\tmileage\tseller\tseller_approved\tsale_doc\n"
            "WA1GAAFY5R2000777\tWA1GAAFY5R2000777\t18k\tGeico\tyes\tSalvage (OH)\n"
            "WA1GAAFY5R2000778\tWA1GAAFY5R2000778\t20k\tGeico\tyes\tSalvage (OH)\n",
            encoding="utf-8",
        )
        self.assertEqual(
            monitor.main(["--repo-root", str(self.tmp), "plan", "--search", "audi-q5-2021-2024", "--raw", str(bad_id_tsv)]),
            monitor.EXIT_LAYOUT,
        )

        # 5) Missing mileage on >50% of >=2 rows -> EXIT_LAYOUT (4); 1/2 (50%) allowed without false positive
        no_mi_tsv = self.tmp / "no_mi.tsv"
        no_mi_tsv.write_text(
            "# all=2 observed_at=2026-12-26T20:00:00Z\n"
            "lot_id\tvin\tmileage\tseller\tseller_approved\tsale_doc\n"
            "1-82222221\tWA1GAAFY5R2000777\t---\tGeico\tyes\tSalvage (OH)\n"
            "1-82222222\tWA1GAAFY5R2000778\t---\tGeico\tyes\tSalvage (OH)\n",
            encoding="utf-8",
        )
        self.assertEqual(
            monitor.main(["--repo-root", str(self.tmp), "plan", "--search", "audi-q5-2021-2024", "--raw", str(no_mi_tsv)]),
            monitor.EXIT_LAYOUT,
        )
        half_mi_tsv = self.tmp / "half_mi.tsv"
        half_mi_tsv.write_text(
            "# all=2 observed_at=2026-12-26T20:00:00Z\n"
            "lot_id\tvin\tmileage\tseller\tseller_approved\tsale_doc\n"
            "1-82222221\tWA1GAAFY5R2000777\t---\tGeico\tyes\tSalvage (OH)\n"
            "1-82222222\tWA1GAAFY5R2000778\t20,000 mi Actual\tGeico\tyes\tSalvage (OH)\n",
            encoding="utf-8",
        )
        self.assertEqual(
            monitor.main(["--repo-root", str(self.tmp), "plan", "--search", "audi-q5-2021-2024", "--raw", str(half_mi_tsv)]),
            0,
        )

    def test_publish_clears_counteroffer_usd_when_new_future_round_opens(self) -> None:
        # Put existing 0-46616776 into bidding + counteroffer ($15,500)
        self.assertEqual(
            reg.main([
                "--repo-root", str(self.tmp), "decide",
                "--lot", "0-46616776",
                "--decision", "bidding",
                "--auction-state", "counteroffer",
                "--counteroffer", "15500",
                "--reason", "Insurer countered",
            ]),
            0,
        )

        # Also attach a `history.current_resolved.live_at_gmt` later than `listing.auction_start_gmt` to verify
        # registry.py:apply_public_auction_state reads lot.history internally WITHOUT monitor.py touching lot.history!
        l_seed = reg.load_all_lots(self.tmp)["0-46616776"]
        v_seed = reg.load_all_vehicles(self.tmp)["WA1EAAFY0R2054190"]
        l_seed["history"] = {
            "iaai_item_id": None,
            "last_checked_at": "2026-12-23T15:00:00Z",
            "sold_confirmed": False,
            "latest_status": "On Approval",
            "sale_type": "On Approval",
            "seller_reserve_usd": None,
            "current_resolved": {"live_at_gmt": "2026-12-27 14:30"},
            "rounds": [],
            "unresolved_conflicts": [],
            "sources": [],
            "coverage": {},
        }
        reg.save_lot_card(self.tmp, l_seed, v_seed, sibling_lots=[l_seed])

        # Case A: Incoming date equal to history.current_resolved.live_at_gmt (2026-12-27 14:30) -> NOT a new round,
        # so counteroffer & amount MUST remain intact!
        raw_same = self.tmp / "raw_same_round.json"
        raw_same.write_text(json.dumps({
            "schema_version": 1, "status": "ok", "search_url": "x",
            "observed_at": "2026-12-26T18:00:00Z", "counter_after": 1,
            "lots": [{
                "lot_id": "0-46616776", "vin": "WA1EAAFY0R2054190", "year": 2024, "horsepower": 261,
                "odometer_mi": 15200, "seller": "Arbella Insurance Company", "seller_approved": True,
                "sale_doc": "Salvage (MA)", "export_ok": True, "location": "Boston South (MA)",
                "damage": "Left front", "secondary_damage": "None", "status": "Run and Drive",
                "auction_start_gmt": "2026-12-27 14:30", "current_bid_usd": 14500, "sale_status": "upcoming",
            }],
        }), encoding="utf-8")
        rep_same = self.tmp / "build_same.json"
        self.assertEqual(monitor.main(["--repo-root", str(self.tmp), "build", "--search", "audi-q5-2021-2024", "--raw", str(raw_same), "--out", str(rep_same)]), 0)
        self.assertEqual(monitor.main(["--repo-root", str(self.tmp), "publish", "--report", str(rep_same)]), 0)
        lot_same = reg.load_all_lots(self.tmp)["0-46616776"]
        self.assertEqual(lot_same["auction_state"], "counteroffer")
        self.assertEqual(lot_same["counteroffer_usd"], 15500)
        self.assertEqual(reg.main(["--repo-root", str(self.tmp), "audit"]), 0)

        # Case B: New future auction date (2026-12-30 14:30) strictly later than both listing & history -> transitions to upcoming AND clears counteroffer_usd!
        raw_next = self.tmp / "raw_next_round.json"
        raw_next.write_text(json.dumps({
            "schema_version": 1, "status": "ok", "search_url": "x",
            "observed_at": "2026-12-26T20:00:00Z", "counter_after": 1,
            "lots": [{
                "lot_id": "0-46616776", "vin": "WA1EAAFY0R2054190", "year": 2024, "horsepower": 261,
                "odometer_mi": 15200, "seller": "Arbella Insurance Company", "seller_approved": True,
                "sale_doc": "Salvage (MA)", "export_ok": True, "location": "Boston South (MA)",
                "damage": "Left front", "secondary_damage": "None", "status": "Run and Drive",
                "auction_start_gmt": "2026-12-30 14:30", "current_bid_usd": 500, "sale_status": "upcoming",
            }],
        }), encoding="utf-8")
        rep_next = self.tmp / "build_next.json"
        self.assertEqual(monitor.main(["--repo-root", str(self.tmp), "build", "--search", "audi-q5-2021-2024", "--raw", str(raw_next), "--out", str(rep_next)]), 0)
        self.assertEqual(monitor.main(["--repo-root", str(self.tmp), "publish", "--report", str(rep_next)]), 0)
        lot_next = reg.load_all_lots(self.tmp)["0-46616776"]
        self.assertEqual(lot_next["decision"], "bidding")
        self.assertEqual(lot_next["auction_state"], "upcoming")
        self.assertIsNone(lot_next["counteroffer_usd"])
        self.assertEqual(reg.main(["--repo-root", str(self.tmp), "audit"]), 0)

    def test_full_cycle_readonly_plan_build_concurrent_owner_decision_and_git_sync(self) -> None:
        if not shutil.which("git"):
            self.skipTest("git not available")
        import contextlib
        import io
        from unittest import mock

        def git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
            return subprocess.run(["git", *args], cwd=str(cwd), text=True, capture_output=True, check=True)

        # Initialize bare origin + working repo on `main` with tracked state/excluded_lots.json
        origin = Path(tempfile.mkdtemp(prefix="auctioneer-origin-"))
        other = Path(tempfile.mkdtemp(prefix="auctioneer-other-"))
        scratch = Path(tempfile.mkdtemp(prefix="auctioneer-scratch-"))
        self.addCleanup(lambda: shutil.rmtree(origin, ignore_errors=True))
        self.addCleanup(lambda: shutil.rmtree(other, ignore_errors=True))
        self.addCleanup(lambda: shutil.rmtree(scratch, ignore_errors=True))

        git(origin, "init", "--bare", "-b", "main")
        (self.tmp / "state").mkdir(parents=True, exist_ok=True)
        (self.tmp / "state" / "excluded_lots.json").write_text(
            json.dumps({"schema_version": 1, "updated_at": "2026-12-22T07:06:00Z", "lots": {}}, indent=2) + "\n",
            encoding="utf-8",
            newline="\n",
        )

        (self.tmp / ".github").mkdir(parents=True, exist_ok=True)
        shutil.copy2(REPO_ROOT / ".github" / "ownership.json", self.tmp / ".github" / "ownership.json")

        git(self.tmp, "init", "-b", "main")
        git(self.tmp, "config", "user.name", "Test Bot")
        git(self.tmp, "config", "user.email", "test@example.com")
        git(self.tmp, "remote", "add", "origin", str(origin))
        git(self.tmp, "add", ".")
        git(self.tmp, "commit", "-m", "Initial seed")
        git(self.tmp, "push", "-u", "origin", "main")

        # Clone a separate copy simulating concurrent owner decision via GitHub Pages (apply_decision.yml)
        git(other, "clone", str(origin), ".")
        git(other, "config", "user.name", "Owner")
        git(other, "config", "user.email", "owner@example.com")

        # Raw search includes:
        #   - 0-46616776 (existing watching lot -> owner concurrently sets bidding + v_limit=14500)
        #   - 1-66666666 (dealer revealed in details -> excluded_cache_delta)
        #   - 1-88776655 (unknown VIN `ZZ` resolved by mock vPIC -> vpic_cache_delta)
        raw_p = scratch / "raw.json"
        raw_p.write_text(json.dumps({
            "schema_version": 1, "status": "ok", "search_url": "x",
            "observed_at": "2026-12-26T21:00:00Z", "counter_after": 3,
            "lots": [
                {
                    "lot_id": "0-46616776", "vin": "WA1EAAFY0R2054190", "year": 2024, "horsepower": 261,
                    "odometer_mi": 15200, "seller": "Arbella Insurance Company", "seller_approved": True,
                    "sale_doc": "Salvage (MA)", "export_ok": True, "location": "Boston South (MA)",
                    "damage": "Left front", "secondary_damage": "None", "status": "Run and Drive",
                    "auction_start_gmt": "2026-12-29 14:30", "current_bid_usd": 4200, "sale_status": "upcoming",
                },
                {
                    "lot_id": "1-66666666", "vin": "WA1EAAFY4R2000444", "year": 2024, "horsepower": 261,
                    "mileage_k": 20, "seller": "---", "seller_approved": None,
                    "sale_doc": "Salvage (TX)", "export_ok": True, "location": "Dallas (TX)",
                    "damage": "Rear", "status": "Run and Drive",
                    "auction_start_gmt": "2026-12-29 15:00", "current_bid_usd": 0, "sale_status": "upcoming",
                },
                {
                    "lot_id": "1-88776655", "vin": "WA1ZZAFY5R2008855", "year": 2024, "horsepower": 261,
                    "mileage_k": 18, "seller": "Geico", "seller_approved": True,
                    "sale_doc": "Salvage (OH)", "export_ok": True, "location": "Columbus (OH)",
                    "damage": "Front end", "secondary_damage": "None", "status": "Run and Drive",
                    "auction_start_gmt": "2026-12-29 16:00", "current_bid_usd": 500, "sale_status": "upcoming",
                },
            ],
        }), encoding="utf-8")
        det_p = scratch / "details.json"
        det_p.write_text(json.dumps({
            "schema_version": 1, "observed_at": "2026-12-26T21:01:00Z",
            "lots": [
                {"lot_id": "1-66666666", "status": "ok", "vin": "WA1EAAFY4R2000444", "seller": "Lone Star Motors", "seller_approved": False, "sale_doc": "Salvage (TX)", "export_ok": True, "primary_damage": "Rear", "secondary_damage": "None"},
            ],
        }), encoding="utf-8")
        fake_vpic_row = {
            "ErrorCode": "0", "Make": "AUDI", "Model": "Q5", "ModelYear": "2024",
            "Series": "SUV", "Series2": "", "Trim": "quattro Prestige", "Trim2": "",
            "BodyClass": "Sport Utility Vehicle (SUV)/Multi-Purpose Vehicle (MPV)",
            "DriveType": "AWD/All-Wheel Drive", "EngineHP": "261",
            "FuelTypePrimary": "Gasoline", "FuelTypeSecondary": "", "ElectrificationLevel": "",
        }

        plan_p = scratch / "plan.json"
        rep_p = scratch / "build.json"
        with mock.patch.object(monitor.vin_validator, "fetch_vpic_batch", return_value=[fake_vpic_row]):
            self.assertEqual(
                monitor.main([
                    "--repo-root", str(self.tmp), "plan", "--search", "audi-q5-2021-2024",
                    "--raw", str(raw_p), "--vpic-mode", "auto", "--out", str(plan_p),
                ]),
                0,
            )
            self.assertEqual(git(self.tmp, "status", "--porcelain").stdout.strip(), "")
            self.assertEqual(
                monitor.main([
                    "--repo-root", str(self.tmp), "build", "--search", "audi-q5-2021-2024",
                    "--raw", str(raw_p), "--details", str(det_p),
                    "--vpic-mode", "auto", "--write-snapshot", "--update-cache", "--out", str(rep_p),
                ]),
                0,
            )

        # Working tree MUST be 100% clean after both `plan` and `build`!
        self.assertEqual(git(self.tmp, "status", "--porcelain").stdout.strip(), "")

        # While build just finished and BEFORE sync/publish runs, owner pushes a decision to origin/main!
        owner_dec_p = scratch / "owner_decide.json"
        self.assertEqual(
            reg.main([
                "--repo-root", str(other), "decide",
                "--lot", "0-46616776",
                "--decision", "bidding",
                "--v-limit", "14500",
                "--reason", "Owner picked on web board",
                "--out", str(owner_dec_p),
            ]),
            0,
        )
        self.assertEqual(
            git_sync.main(["publish", "--zone", "core", "--repo-root", str(other), "--from-report", str(owner_dec_p)]),
            git_sync.EXIT_OK,
        )

        # Step 5.1: `git_sync.py sync` on 100% clean tree pulls owner's concurrent decision cleanly!
        buf_sync = io.StringIO()
        with contextlib.redirect_stdout(buf_sync):
            rc_sync = git_sync.main(["sync", "--repo-root", str(self.tmp)])
        self.assertEqual(rc_sync, git_sync.EXIT_OK, buf_sync.getvalue())
        self.assertTrue(json.loads(buf_sync.getvalue())["rebased"])

        # Introduce an unrelated dirty edit to another tracked card in registry/ before publish -> MUST NOT enter the commit!
        unrelated_dirty = self.tmp / "registry" / "lots" / "audi-q5-2021-2024" / "1-70783406.md"
        orig_unrelated = unrelated_dirty.read_text(encoding="utf-8")
        unrelated_dirty.write_text(orig_unrelated + "\n## Заметки\n\nUnrelated local uncommitted edit.\n", encoding="utf-8", newline="\n")

        # Step 5.2: `monitor.py publish --out pub.json` (local write only)
        pub_p = scratch / "pub.json"
        self.assertEqual(
            monitor.main([
                "--repo-root", str(self.tmp), "publish",
                "--report", str(rep_p), "--out", str(pub_p),
            ]),
            0,
        )
        pub_data = json.loads(pub_p.read_text(encoding="utf-8"))
        self.assertTrue(pub_data["snapshot_written"])
        self.assertEqual(pub_data["snapshot_path"], "snapshots/audi-q5-2021-2024/2026-12-26T2100Z.csv")
        self.assertTrue(pub_data["excluded_cache_updated"])
        self.assertTrue(pub_data["vpic_cache_updated"])
        self.assertIn("snapshots/audi-q5-2021-2024/2026-12-26T2100Z.csv", pub_data["modified_files"])
        self.assertIn("state/excluded_lots.json", pub_data["modified_files"])
        self.assertIn("state/vpic_cache.json", pub_data["modified_files"])
        self.assertNotIn("registry/lots/audi-q5-2021-2024/1-70783406.md", pub_data["modified_files"])
        self.assertNotIn("committed", pub_data)

        # Step 5.3: `git_sync.py publish --zone core --from-report pub.json` commits & pushes ONLY `modified_files`!
        buf_gp = io.StringIO()
        with contextlib.redirect_stdout(buf_gp):
            rc_gp = git_sync.main(["publish", "--zone", "core", "--repo-root", str(self.tmp), "--from-report", str(pub_p)])
        self.assertEqual(rc_gp, git_sync.EXIT_OK, buf_gp.getvalue())
        gp_out = json.loads(buf_gp.getvalue())
        self.assertTrue(gp_out["committed"])
        self.assertTrue(gp_out["pushed"])

        # Verify concurrent owner decision was PRESERVED, caches merged, snapshot written, and unrelated file excluded!
        lots_after = reg.load_all_lots(self.tmp)
        self.assertEqual(lots_after["0-46616776"]["decision"], "bidding")
        self.assertEqual(lots_after["0-46616776"]["v_limit_usd"], 14500)
        self.assertEqual(lots_after["0-46616776"]["decision_reason"], "Owner picked on web board")
        self.assertEqual(lots_after["0-46616776"]["listing"]["current_bid_usd"], 4200)

        excl = json.loads((self.tmp / "state" / "excluded_lots.json").read_text(encoding="utf-8"))
        self.assertIn("1-66666666", excl["lots"])
        vpic_c = json.loads((self.tmp / "state" / "vpic_cache.json").read_text(encoding="utf-8"))
        self.assertIn("WA1ZZAFY:2024", vpic_c["entries"])
        self.assertTrue((self.tmp / "snapshots" / "audi-q5-2021-2024" / "2026-12-26T2100Z.csv").is_file())

        committed_files = git(self.tmp, "diff-tree", "--no-commit-id", "--name-only", "-r", "HEAD").stdout.splitlines()
        self.assertNotIn("registry/lots/audi-q5-2021-2024/1-70783406.md", committed_files)
        self.assertIn("registry/lots/audi-q5-2021-2024/1-70783406.md", git(self.tmp, "status", "--porcelain").stdout)

        # Restore unrelated card to confirm zero other dirty files remain
        unrelated_dirty.write_text(orig_unrelated, encoding="utf-8", newline="\n")
        self.assertEqual(git(self.tmp, "status", "--porcelain").stdout.strip(), "")
        self.assertEqual(reg.main(["--repo-root", str(self.tmp), "audit"]), 0)

    def test_details_tsv_loss_type_preservation_and_dash_normalization(self) -> None:
        import contextlib
        import io

        snap_dir = self.tmp / "snapshots" / "audi-q5-2021-2024"
        initial_snaps = sorted(p.name for p in snap_dir.glob("*.csv"))
        excl_path = self.tmp / "state" / "excluded_lots.json"

        raw_tsv = self.tmp / "raw_loss.tsv"
        raw_tsv.write_text(
            "# all=4 observed_at=2026-12-26T22:00:00Z\n"
            "lot_id\tvin\thp\tmileage\tseller\tseller_approved\tsale_doc\texport_ok\tlocation\tdamage\tstatus\test\tauction_start\tbid\tbuy_now\tsale_status\n"
            # 1) raw has "Collision | Front end"; details has loss_type="---", secondary_damage="---" -> preserves "Collision | Front end" & secondary_checked=True
            "1-83000001\tWA1GAAFY5R2000801\t261HP\t18,000 mi Actual\t---\t?\tSalvage (OH)\tyes\tCleveland (OH)\tCollision | Front end\tRun and Drive\t$11,000 - $15,000\tMon 28 Dec, 18:30 GMT+4\t$500\t\tOpened auction\n"
            # 2) raw has "Front end"; details reveals loss_type="Rollover" -> MUST exclude as damage_loss:rollover!
            "1-83000002\tWA1GAAFY5R2000802\t261HP\t19,000 mi Actual\t---\t?\tSalvage (OH)\tyes\tCleveland (OH)\tFront end\tRun and Drive\t$11,000 - $15,000\tMon 28 Dec, 18:30 GMT+4\t$500\t\tOpened auction\n"
            # 3) raw has "Collision | Rear"; details has empty loss_type -> preserves "Collision | Rear"; empty secondary_damage is rejected fail-closed!
            "1-83000003\tWA1GAAFY5R2000803\t261HP\t20,000 mi Actual\t---\t?\tSalvage (OH)\tyes\tCleveland (OH)\tCollision | Rear\tRun and Drive\t$11,000 - $15,000\tMon 28 Dec, 18:30 GMT+4\t$500\t\tOpened auction\n"
            # 4) raw has "Front end"; details supplies explicit loss_type="Collision" & secondary_damage="None"
            "1-83000004\tWA1GAAFY5R2000804\t261HP\t21,000 mi Actual\t---\t?\tSalvage (OH)\tyes\tCleveland (OH)\tFront end\tRun and Drive\t$11,000 - $15,000\tMon 28 Dec, 18:30 GMT+4\t$500\t\tOpened auction\n",
            encoding="utf-8",
        )

        # Fail-closed check: empty secondary_damage for 1-83000003 (status=ok) MUST return EXIT_INCOMPLETE (2) without writing snapshot/cache!
        det_empty_sec = self.tmp / "det_loss_empty_sec.tsv"
        det_empty_sec.write_text(
            "lot_id\tvin\tseller\tseller_approved\tsale_doc\texport_ok\tloss_type\tprimary_damage\tsecondary_damage\tvehicle_status\tairbags\tkeys\n"
            "1-83000001\tWA1GAAFY5R2000801\tGeico\tyes\tSalvage (OH)\tyes\t---\tFront end\t---\tRun and Drive\tIntact\tPresent\n"
            "1-83000002\tWA1GAAFY5R2000802\tGeico\tyes\tSalvage (OH)\tyes\tRollover\tFront end\tNone\tRun and Drive\tIntact\tPresent\n"
            "1-83000003\tWA1GAAFY5R2000803\tGeico\tyes\tSalvage (OH)\tyes\t\tRear\t\tRun and Drive\tIntact\tPresent\n"
            "1-83000004\tWA1GAAFY5R2000804\tGeico\tyes\tSalvage (OH)\tyes\tCollision\tFront end\tNone\tRun and Drive\tIntact\tPresent\n",
            encoding="utf-8",
        )
        buf_inc = io.StringIO()
        with contextlib.redirect_stdout(buf_inc):
            rc_inc = monitor.main([
                "--repo-root", str(self.tmp), "build", "--search", "audi-q5-2021-2024",
                "--raw", str(raw_tsv), "--details", str(det_empty_sec),
                "--write-snapshot", "--update-cache",
            ])
        self.assertEqual(rc_inc, monitor.EXIT_INCOMPLETE)
        out_inc = json.loads(buf_inc.getvalue())
        self.assertEqual(out_inc["status"], "incomplete")
        self.assertEqual(out_inc["missing_detail_ids"], [])
        self.assertEqual(out_inc["incomplete_secondary_detail_ids"], ["1-83000003"])
        self.assertEqual(sorted(p.name for p in snap_dir.glob("*.csv")), initial_snaps)
        self.assertFalse(excl_path.exists())

        # Happy path: 1-83000003 has explicit secondary_damage=None while keeping loss_type="" and raw "Collision | Rear"
        det_tsv = self.tmp / "det_loss.tsv"
        det_tsv.write_text(
            "lot_id\tvin\tseller\tseller_approved\tsale_doc\texport_ok\tloss_type\tprimary_damage\tsecondary_damage\tvehicle_status\tairbags\tkeys\n"
            "1-83000001\tWA1GAAFY5R2000801\tGeico\tyes\tSalvage (OH)\tyes\t---\tFront end\t---\tRun and Drive\tIntact\tPresent\n"
            "1-83000002\tWA1GAAFY5R2000802\tGeico\tyes\tSalvage (OH)\tyes\tRollover\tFront end\tNone\tRun and Drive\tIntact\tPresent\n"
            "1-83000003\tWA1GAAFY5R2000803\tGeico\tyes\tSalvage (OH)\tyes\t\tRear\tNone\tRun and Drive\tIntact\tPresent\n"
            "1-83000004\tWA1GAAFY5R2000804\tGeico\tyes\tSalvage (OH)\tyes\tCollision\tFront end\tNone\tRun and Drive\tIntact\tPresent\n",
            encoding="utf-8",
        )
        build_out = self.tmp / "build_loss.json"
        self.assertEqual(
            monitor.main([
                "--repo-root", str(self.tmp), "build", "--search", "audi-q5-2021-2024",
                "--raw", str(raw_tsv), "--details", str(det_tsv), "--update-cache", "--out", str(build_out),
            ]),
            0,
        )
        rep = json.loads(build_out.read_text(encoding="utf-8"))
        self.assertEqual(rep["excluded_by_reason"].get("damage_loss:rollover"), 1)
        self.assertIn("1-83000002", rep["excluded_cache_delta"])
        self.assertFalse(excl_path.exists())
        by_id = {p["lot_id"]: p for p in rep["passing"]}
        self.assertNotIn("1-83000002", by_id)

        # Persist excluded cache via publish, then verify repeat plan excludes 1-83000002 without re-opening!
        self.assertEqual(
            monitor.main(["--repo-root", str(self.tmp), "publish", "--report", str(build_out)]),
            0,
        )
        plan_again = self.tmp / "plan_loss_again.json"
        self.assertEqual(
            monitor.main(["--repo-root", str(self.tmp), "plan", "--search", "audi-q5-2021-2024", "--raw", str(raw_tsv), "--out", str(plan_again)]),
            0,
        )
        plan_ag = json.loads(plan_again.read_text(encoding="utf-8"))
        self.assertEqual(plan_ag["excluded_by_reason"].get("damage_loss:rollover"), 1)
        self.assertNotIn("1-83000002", [d["lot_id"] for d in plan_ag["detail_urls"]])

        # 1-83000001: preserved "Collision | Front end" & normalized "---" -> "None" (secondary_checked=True)
        self.assertEqual(by_id["1-83000001"]["damage"], "Collision | Front end")
        self.assertEqual(by_id["1-83000001"]["secondary_damage"], "None")
        self.assertTrue(by_id["1-83000001"]["_meta"]["secondary_checked"])
        self.assertNotIn("secondary_unchecked", by_id["1-83000001"]["_meta"]["flags"])

        # 1-83000003: preserved "Collision | Rear" with explicit None secondary_damage
        self.assertEqual(by_id["1-83000003"]["damage"], "Collision | Rear")
        self.assertEqual(by_id["1-83000003"]["secondary_damage"], "None")
        self.assertTrue(by_id["1-83000003"]["_meta"]["secondary_checked"])
        self.assertNotIn("secondary_unchecked", by_id["1-83000003"]["_meta"]["flags"])

        # 1-83000004: explicit loss_type combined cleanly with primary_damage
        self.assertEqual(by_id["1-83000004"]["damage"], "Collision | Front end")
        self.assertEqual(by_id["1-83000004"]["secondary_damage"], "None")
        self.assertTrue(by_id["1-83000004"]["_meta"]["secondary_checked"])

    def test_iso3779_year_fallback_sub1000_mileage_and_extended_timezones(self) -> None:
        from datetime import datetime, timezone

        # 1) ISO 3779 year fallback catches MY2020 ('L') and MY2025 ('S') even when `year` column is omitted from TSV
        raw_yrs = self.tmp / "raw_yrs.tsv"
        raw_yrs.write_text(
            "# all=3 observed_at=2026-12-26T22:00:00Z\n"
            "lot_id\tvin\thp\tmileage\tseller\tseller_approved\tsale_doc\texport_ok\tlocation\tdamage\tstatus\test\tauction_start\tbid\tbuy_now\tsale_status\n"
            "1-84000001\tWA1BAAFY5L2000101\t261HP\t25,000 mi Actual\tGeico\tyes\tSalvage (OH)\tyes\tCleveland (OH)\tFront end\tRun and Drive\t$9,000 - $12,000\t2026-12-28 14:30 GMT\t$500\t\tupcoming\n"
            "1-84000002\tWA1BAAFY5S2000102\t261HP\t5,000 mi Actual\tGeico\tyes\tSalvage (OH)\tyes\tCleveland (OH)\tFront end\tRun and Drive\t$18,000 - $24,000\t2026-12-28 14:30 GMT\t$500\t\tupcoming\n"
            "1-84000003\tWA1BAAFY5R2000103\t261HP\t500 Actual\tGeico\tyes\tSalvage (OH)\tyes\tCleveland (OH)\tFront end\tRun and Drive\t$18,000 - $24,000\tDec 28, 2026 10:30 AM EST\t$500\t\tupcoming\n",
            encoding="utf-8",
        )
        build_out = self.tmp / "build_yrs.json"
        self.assertEqual(
            monitor.main([
                "--repo-root", str(self.tmp), "build", "--search", "audi-q5-2021-2024",
                "--raw", str(raw_yrs), "--allow-incomplete-details", "--out", str(build_out),
            ]),
            0,
        )
        rep = json.loads(build_out.read_text(encoding="utf-8"))
        self.assertEqual(rep["excluded_by_reason"].get("year_out_of_range:2020"), 1)
        self.assertEqual(rep["excluded_by_reason"].get("year_out_of_range:2025"), 1)
        self.assertEqual(rep["passed_count"], 1)
        # 500 Actual -> 500 mi -> mileage_k = 1 (NOT 500k!), and 10:30 AM EST -> 15:30 GMT!
        self.assertEqual(rep["passing"][0]["lot_id"], "1-84000003")
        self.assertEqual(rep["passing"][0]["mileage_k"], 1)
        self.assertEqual(rep["passing"][0]["auction_start_gmt"], "2026-12-28 15:30")

        # 2) Extended timezone & AM/PM parsing
        ref_dec = datetime(2026, 12, 26, 20, 0, tzinfo=timezone.utc)
        self.assertEqual(monitor_io.normalize_auction_start_gmt("2026-12-28 18:30 GMT+04:00", ref_dt=ref_dec), "2026-12-28 14:30")
        self.assertEqual(monitor_io.normalize_auction_start_gmt("2026-12-28 20:00 UTC+5:30", ref_dt=ref_dec), "2026-12-28 14:30")
        self.assertEqual(monitor_io.normalize_auction_start_gmt("2026-12-28 10:30 EST", ref_dt=ref_dec), "2026-12-28 15:30")
        self.assertEqual(monitor_io.normalize_auction_start_gmt("Dec 28, 2026 2:30 PM CDT", ref_dt=ref_dec), "2026-12-28 19:30")
        self.assertEqual(monitor_io.normalize_auction_start_gmt("Wed 23 Dec 2026, 16:00 CET", ref_dt=ref_dec), "2026-12-23 15:00")
        self.assertEqual(monitor_io.normalize_auction_start_gmt("Mon 28 Dec, 18:30 GMT+04:00", ref_dt=ref_dec), "2026-12-28 14:30")
        self.assertEqual(monitor_io.normalize_auction_start_gmt("Dec 28, 12:30 PM EST", ref_dt=ref_dec), "2026-12-28 17:30")

    def test_build_detail_layout_error_and_not_found_and_publish_summaries(self) -> None:
        import contextlib
        import io

        # 1) Detail `layout_error` must abort `build` with EXIT_LAYOUT (4)
        raw_p = self.tmp / "raw_det_err.json"
        raw_p.write_text(json.dumps({
            "schema_version": 1, "status": "ok", "search_url": "x",
            "observed_at": "2026-12-26T22:00:00Z", "counter_after": 1,
            "lots": [{
                "lot_id": "1-85000001", "vin": "WA1CAAFY1R2000501", "year": 2024, "horsepower": 261,
                "odometer_mi": 12000, "seller": "---", "seller_approved": None,
                "sale_doc": "Salvage (OH)", "export_ok": True, "damage": "Front end", "status": "Run and Drive",
            }],
        }), encoding="utf-8")
        det_layout = self.tmp / "det_layout.json"
        det_layout.write_text(json.dumps({
            "schema_version": 1, "observed_at": "2026-12-26T22:01:00Z",
            "lots": [{"lot_id": "1-85000001", "status": "layout_error", "reason": "Vehicle information block missing"}],
        }), encoding="utf-8")
        self.assertEqual(
            monitor.main(["--repo-root", str(self.tmp), "build", "--search", "audi-q5-2021-2024", "--raw", str(raw_p), "--details", str(det_layout)]),
            monitor.EXIT_LAYOUT,
        )

        # 2) Detail `not_found` (404 in TSV via row_status) succeeds, excludes lot from snapshot, and records `details_not_found`
        det_404 = self.tmp / "det_404.tsv"
        det_404.write_text(
            "lot_id\tvin\tseller\tseller_approved\tsale_doc\texport_ok\tloss_type\tprimary_damage\tsecondary_damage\trow_status\tvehicle_status\tairbags\tkeys\n"
            "1-85000001\tWA1CAAFY1R2000501\t\t\t\t\t\t\t\tnot_found\t\t\t\n",
            encoding="utf-8",
        )
        rep_404 = self.tmp / "build_404.json"
        self.assertEqual(
            monitor.main(["--repo-root", str(self.tmp), "build", "--search", "audi-q5-2021-2024", "--raw", str(raw_p), "--details", str(det_404), "--out", str(rep_404)]),
            0,
        )
        rep_404_data = json.loads(rep_404.read_text(encoding="utf-8"))
        self.assertEqual(rep_404_data["details_not_found"], ["1-85000001"])
        self.assertEqual(rep_404_data["passed_count"], 0)
        self.assertEqual(rep_404_data["excluded_by_reason"].get("detail_not_found"), 1)
        self.assertEqual(rep_404_data["unverified_sellers"], [])

        # 3) Publish pure Discovery `new_lots_summary` (sorted by lot_id, no DESIRE/THUMBS) + read-only `not_seen_in_listing`
        # Seed previous snapshot with:
        #   - 0-46616776 (watching + pending_result -> absent from raw -> card MUST NOT be mutated!)
        #   - 0-46473155 (new + pending_result -> absent from raw -> card MUST NOT be mutated!)
        #   - 1-70783406 (new + not_sold -> absent from raw -> card MUST NOT be mutated!)
        self.assertEqual(reg.main(["--repo-root", str(self.tmp), "decide", "--lot", "0-46616776", "--decision", "watching", "--auction-state", "pending_result"]), 0)
        self.assertEqual(reg.main(["--repo-root", str(self.tmp), "decide", "--lot", "0-46473155", "--decision", "new", "--auction-state", "pending_result"]), 0)
        self.assertEqual(reg.main(["--repo-root", str(self.tmp), "decide", "--lot", "1-70783406", "--decision", "new", "--auction-state", "not_sold"]), 0)
        prev_csv = self.tmp / "snapshots" / "audi-q5-2021-2024" / "2026-12-22T0706Z.csv"
        prev_csv.write_text(
            prev_csv.read_text(encoding="utf-8")
            + "1-70783406,Copart,2024,Premium 45 TFSI,WA1GAAFY1R2000111,15,100,Geico,insurer,Salvage (MA),yes,Boston (MA),Front end,Run and Drive,12000,18000,2026-12-22 15:30,0,,https://bid.cars/en/lot/1-70783406\n",
            encoding="utf-8",
            newline="\n",
        )

        # Two new lots: 1-86000001 (Premium 65k) + 1-86000002 (Prestige 10k)
        raw_pub = self.tmp / "raw_pub.json"
        raw_pub.write_text(json.dumps({
            "schema_version": 1, "status": "ok", "search_url": "x",
            "observed_at": "2026-12-26T23:00:00Z", "counter_after": 2,
            "lots": [
                {
                    "lot_id": "1-86000002", "vin": "WA1CAAFY5R2000602", "year": 2024, "horsepower": 261,
                    "mileage_k": 10, "seller": "Geico", "seller_approved": True,
                    "sale_doc": "Salvage (OH)", "export_ok": True, "damage": "Front end",
                    "secondary_damage": "None", "status": "Run and Drive",
                    "auction_start_gmt": "2026-12-29 15:00", "current_bid_usd": 2000, "buy_now_usd": 17500, "sale_status": "upcoming",
                },
                {
                    "lot_id": "1-86000001", "vin": "WA1GAAFY5R2000601", "year": 2024, "horsepower": 261,
                    "mileage_k": 65, "seller": "Geico", "seller_approved": True,
                    "sale_doc": "Salvage (OH)", "export_ok": True, "damage": "Front end",
                    "secondary_damage": "None", "status": "Run and Drive",
                    "auction_start_gmt": "2026-12-29 14:30", "current_bid_usd": 1000, "sale_status": "upcoming",
                },
            ],
        }), encoding="utf-8")
        rep_pub = self.tmp / "build_pub.json"
        self.assertEqual(
            monitor.main(["--repo-root", str(self.tmp), "build", "--search", "audi-q5-2021-2024", "--raw", str(raw_pub), "--out", str(rep_pub)]),
            0,
        )
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = monitor.main(["--repo-root", str(self.tmp), "publish", "--report", str(rep_pub)])
        self.assertEqual(rc, 0)
        pub_out = json.loads(buf.getvalue())

        # Pure Discovery output: no THUMBS, no DESIRE, no disappeared mutation, no BOARD.md
        for removed_k in ("lots_marked_disappeared", "disappeared_summary", "thumbs_resolved", "thumbs_fallback_local", "thumbs_missing"):
            self.assertNotIn(removed_k, pub_out)
        self.assertFalse((self.tmp / "BOARD.md").exists())
        self.assertNotIn("BOARD.md", pub_out["modified_files"])

        # new_lots_summary sorted deterministically by lot_id with pure Discovery fields only
        nls = pub_out["new_lots_summary"]
        self.assertEqual([x["lot_id"] for x in nls], ["1-86000001", "1-86000002"])
        expected_nls_keys = {
            "lot_id", "vin", "year", "trim", "mileage_k", "damage",
            "current_bid_usd", "buy_now_usd", "auction_start_gmt", "url",
        }
        for row in nls:
            self.assertEqual(set(row.keys()), expected_nls_keys)
            for forbidden_k in ("d_display", "d_min", "d_max", "provisional", "thumb_status"):
                self.assertNotIn(forbidden_k, row)
        self.assertEqual(nls[1]["buy_now_usd"], 17500)
        self.assertEqual(nls[0]["trim"], "Premium 45 TFSI")

        # Read-only not_seen_in_listing: watching first, NO old_auction_state/new_auction_state, ZERO card mutations!
        ns = pub_out["not_seen_in_listing"]
        self.assertEqual(ns[0]["lot_id"], "0-46616776")
        self.assertEqual(ns[0]["decision"], "watching")
        self.assertEqual(ns[0]["auction_state"], "pending_result")
        self.assertTrue(ns[0]["absent_from_raw"])
        for entry in ns:
            self.assertNotIn("old_auction_state", entry)
            self.assertNotIn("new_auction_state", entry)

        ns_by_id = {x["lot_id"]: x for x in ns}
        self.assertEqual(ns_by_id["0-46473155"]["auction_state"], "pending_result")
        self.assertEqual(ns_by_id["1-70783406"]["auction_state"], "not_sold")

        lots_after = reg.load_all_lots(self.tmp)
        self.assertEqual(lots_after["0-46616776"]["auction_state"], "pending_result")
        self.assertEqual(lots_after["0-46473155"]["auction_state"], "pending_result")
        self.assertEqual(lots_after["1-70783406"]["auction_state"], "not_sold")
        for absent_lid in ("0-46616776", "0-46473155", "1-70783406"):
            self.assertNotIn(f"registry/lots/audi-q5-2021-2024/{absent_lid}.md", pub_out["modified_files"])
        self.assertEqual(reg.main(["--repo-root", str(self.tmp), "audit"]), 0)

    def test_t5_media_layer_isolation_and_legacy_listing_thumb_rejected(self) -> None:
        import thumbs  # noqa: WPS433

        # 1) monitor.publish updates listing while preserving lot.media untouched
        raw_p = self.tmp / "raw_t5.json"
        raw_p.write_text(json.dumps({
            "schema_version": 1, "status": "ok", "search_url": "x",
            "observed_at": "2026-12-27T01:00:00Z", "counter_after": 1,
            "lots": [{
                "lot_id": "0-46616776", "vin": "WA1EAAFY0R2054190", "year": 2024, "horsepower": 261,
                "odometer_mi": 15200, "seller": "Arbella Insurance Company", "seller_approved": True,
                "sale_doc": "Salvage (MA)", "export_ok": True, "location": "Boston South (MA)",
                "damage": "Left front", "secondary_damage": "None", "status": "Run and Drive",
                "auction_start_gmt": "2026-12-30 14:30", "current_bid_usd": 3333, "sale_status": "upcoming",
            }],
        }), encoding="utf-8")
        rep_p = self.tmp / "build_t5.json"
        self.assertEqual(monitor.main(["--repo-root", str(self.tmp), "build", "--search", "audi-q5-2021-2024", "--raw", str(raw_p), "--out", str(rep_p)]), 0)
        self.assertEqual(monitor.main(["--repo-root", str(self.tmp), "publish", "--report", str(rep_p)]), 0)

        lot = reg.load_all_lots(self.tmp)["0-46616776"]
        self.assertEqual(lot["listing"]["current_bid_usd"], 3333)
        self.assertEqual(lot["media"]["thumb_url"], "https://vis.iaai.com/resizer?imageKeys=test&width=400&height=300")
        self.assertEqual(lot["media"]["source"], "vinscan")
        self.assertNotIn("thumb_url", lot["listing"])

        # 2) Legacy listing.thumb_url injected directly into YAML on disk is rejected by both registry.audit and thumbs.audit
        lot_path = self.tmp / "registry" / "lots" / "audi-q5-2021-2024" / "0-46616776.md"
        raw_md = lot_path.read_text(encoding="utf-8")
        lot_path.write_text(
            raw_md.replace("  open_questions: []\n", "  open_questions: []\n  thumb_url: https://vis.iaai.com/resizer?imageKeys=bad&width=400&height=300\n", 1),
            encoding="utf-8",
            newline="\n",
        )
        self.assertEqual(reg.main(["--repo-root", str(self.tmp), "audit"]), reg.EXIT_AUDIT_FAIL)
        self.assertEqual(thumbs.main(["--repo-root", str(self.tmp), "audit"]), thumbs.EXIT_AUDIT_FAIL)

    def test_vpic_fallback_provenance_and_sibling_lot_rerender_on_vehicle_update(self) -> None:
        # Seed an existing VIN with low-confidence unknown trim + older sibling lot carrying manual ## Заметки
        vin_up = "WA1ZZAFY5R2099001"
        old_lid = "0-40000001"
        new_lid = "0-40000002"
        v_old = reg.create_vehicle(
            vin=vin_up, line="audi-q5-2021-2024", make="Audi", model="Q5", year=2024,
            trim="unknown", engine="45 TFSI", body="SUV", drive="AWD",
            observed_at="2026-12-25T10:00:00Z", source="vin_rules_low", actor="monitor", lot_id=old_lid,
        )
        v_old["_notes"] = "## Заметки\n\nРучная заметка на VIN."
        l_old = {
            "schema_version": 3, "entity": "lot", "lot_id": old_lid, "vin": vin_up, "line": "audi-q5-2021-2024",
            "platform": "IAAI", "url": f"https://bid.cars/en/lot/{old_lid}",
            "first_seen_at": "2026-12-25T10:00:00Z", "last_seen_at": "2026-12-25T10:00:00Z", "first_snapshot": None,
            "auction_state": "not_sold", "decision": "watching", "decision_reason": None, "decision_at": None,
            "v_limit_usd": None, "counteroffer_usd": None,
            "listing": {"mileage_k": 25, "mileage_conf": 100, "odometer_status": "Actual", "seller": "Geico", "seller_approved": True, "seller_status": "insurer", "sale_doc": "Salvage (OH)", "export_ok": True, "location": "Columbus (OH)", "damage": "Front end", "secondary_damage": "None", "secondary_checked": True, "vehicle_status": "Run and Drive", "airbags": "Intact", "keys": "Present", "est_min_usd": 12000, "est_max_usd": 17000, "auction_start_gmt": "2026-12-26 14:30", "current_bid_usd": 0, "buy_now_usd": None, "open_questions": []},
            "media": None, "history": None, "repair": None, "value": None,
            "_notes": "## Заметки\n\nРучная заметка на старом сиблинг-лоте.",
        }
        reg.save_vehicle_card(self.tmp, v_old, [l_old])
        reg.save_lot_card(self.tmp, l_old, v_old, sibling_lots=[l_old])

        # Verify old sibling lot starts with provisional D and unknown_vin warning
        old_lot_path = self.tmp / "registry" / "lots" / "audi-q5-2021-2024" / f"{old_lid}.md"
        self.assertIn("provisional", old_lot_path.read_text(encoding="utf-8"))

        # Publish a monitor report with:
        # 1) relist `0-40000002` for `vin_up` resolved by vPIC (`vpic_fallback` / `vpic`) -> upgrades vehicle + rerenders old sibling `0-40000001`!
        # 2) brand-new VIN `WA1ZZAFY9R2099002` with `vpic_unmapped` / `unknown` -> MUST stay `vin_rules_low`!
        rep_path = self.tmp / "build_vpic_prov.json"
        rep_path.write_text(json.dumps({
            "schema_version": 2,
            "status": "ok",
            "search": "audi-q5-2021-2024",
            "line": "audi-q5-2021-2024",
            "observed_at": "2026-12-27T15:00:00Z",
            "snapshot_path": "snapshots/audi-q5-2021-2024/2026-12-27T1500Z.csv",
            "raw_lot_ids": [new_lid, "0-40000003"],
            "diff": {"new_in_snapshot": [new_lid, "0-40000003"], "disappeared_lots": [], "changed_lots": []},
            "passing": [
                {
                    "lot_id": new_lid, "auction": "IAAI", "year": 2024, "trim": "Premium Plus 45 TFSI",
                    "vin": vin_up, "mileage_k": 25, "mileage_conf": 100, "seller": "Geico",
                    "seller_status": "insurer", "sale_doc": "Salvage (OH)", "export_ok": "yes",
                    "location": "Columbus (OH)", "damage": "Front end", "status": "Run and Drive",
                    "est_min_usd": 12000, "est_max_usd": 17000, "auction_start_gmt": "2026-12-30 14:30",
                    "current_bid_usd": 0, "buy_now_usd": "", "url": f"https://bid.cars/en/lot/{new_lid}",
                    "secondary_damage": "None", "sale_status": "upcoming",
                    "_meta": {
                        "secondary_checked": True, "airbags": "Intact", "keys": "Present",
                        "odometer_status": "Actual", "flags": [], "vin_warnings": [],
                        "doc_class": "salvage", "seller_approved": True,
                        "canonical_trim": "Premium Plus", "canonical_engine": "45 TFSI",
                        "body": "SUV", "drive": "AWD",
                        "decode_source": "vpic_fallback", "decode_confidence": "vpic",
                    },
                },
                {
                    "lot_id": "0-40000003", "auction": "IAAI", "year": 2024, "trim": "unknown",
                    "vin": "WA1ZZAFY9R2099002", "mileage_k": 30, "mileage_conf": 100, "seller": "Geico",
                    "seller_status": "insurer", "sale_doc": "Salvage (OH)", "export_ok": "yes",
                    "location": "Columbus (OH)", "damage": "Front end", "status": "Run and Drive",
                    "est_min_usd": 12000, "est_max_usd": 17000, "auction_start_gmt": "2026-12-30 14:30",
                    "current_bid_usd": 0, "buy_now_usd": "", "url": "https://bid.cars/en/lot/0-40000003",
                    "secondary_damage": "None", "sale_status": "upcoming",
                    "_meta": {
                        "secondary_checked": True, "airbags": "Intact", "keys": "Present",
                        "odometer_status": "Actual", "flags": ["unknown_vin"], "vin_warnings": [],
                        "doc_class": "salvage", "seller_approved": True,
                        "canonical_trim": "unknown", "canonical_engine": "45 TFSI",
                        "body": "SUV", "drive": "AWD",
                        "decode_source": "vpic_unmapped", "decode_confidence": "unknown",
                    },
                },
            ],
        }), encoding="utf-8")

        self.assertEqual(
            monitor.main(["--repo-root", str(self.tmp), "publish", "--report", str(rep_path)]),
            0,
        )

        vehs = reg.load_all_vehicles(self.tmp)
        # 1) vpic_fallback upgraded trim AND recorded provenance source = `vpic` (rank 20)
        self.assertEqual(vehs[vin_up]["vehicle"]["trim"], "Premium Plus")
        self.assertEqual(vehs[vin_up]["provenance"]["trim"]["source"], "vpic")
        self.assertIn("Ручная заметка на VIN.", (self.tmp / "registry" / "vehicles" / "audi-q5-2021-2024" / f"{vin_up}.md").read_text(encoding="utf-8"))
        # 2) vpic_unmapped stayed `vin_rules_low` (rank 10)
        self.assertEqual(vehs["WA1ZZAFY9R2099002"]["provenance"]["trim"]["source"], "vin_rules_low")
        # 3) Older untouched sibling lot `0-40000001` WAS re-rendered with exact D & no unknown_vin, keeping ## Заметки!
        old_md_after = old_lot_path.read_text(encoding="utf-8")
        self.assertNotIn("provisional", old_md_after)
        self.assertNotIn("trim: unknown", old_md_after)
        self.assertIn("Premium Plus", old_md_after)
        self.assertIn("Ручная заметка на старом сиблинг-лоте.", old_md_after)
        self.assertEqual(reg.main(["--repo-root", str(self.tmp), "audit"]), 0)

    def test_detail_unknown_sale_status_does_not_overwrite_listing_sale_status(self) -> None:
        raw_p = self.tmp / "raw_sale_status.json"
        raw_p.write_text(json.dumps({
            "schema_version": 1, "status": "ok", "search_url": "x",
            "observed_at": "2026-12-27T21:00:00Z", "counter_after": 3,
            "lots": [
                {
                    "lot_id": "1-88000001", "vin": "WA1CAAFY5R2000801", "year": 2024, "horsepower": 261,
                    "odometer_mi": 15000, "seller": "Geico", "seller_approved": True,
                    "sale_doc": "Salvage (OH)", "export_ok": True, "damage": "Front end",
                    "status": "Run and Drive", "sale_status": "upcoming",
                },
                {
                    "lot_id": "1-88000002", "vin": "WA1CAAFY7R2000802", "year": 2024, "horsepower": 261,
                    "odometer_mi": 16000, "seller": "Geico", "seller_approved": True,
                    "sale_doc": "Salvage (OH)", "export_ok": True, "damage": "Front end",
                    "status": "Run and Drive", "sale_status": "upcoming",
                },
                {
                    "lot_id": "1-88000003", "vin": "WA1CAAFY9R2000803", "year": 2024, "horsepower": 261,
                    "odometer_mi": 17000, "seller": "Geico", "seller_approved": True,
                    "sale_doc": "Salvage (OH)", "export_ok": True, "damage": "Front end",
                    "status": "Run and Drive", "sale_status": "upcoming",
                },
            ],
        }), encoding="utf-8")

        # 1) JSON details: `unknown` preserves listing `upcoming`, explicit `live` / `on_approval` updates it
        det_json = self.tmp / "det_sale_status.json"
        det_json.write_text(json.dumps({
            "schema_version": 1, "observed_at": "2026-12-27T21:01:00Z",
            "lots": [
                {"lot_id": "1-88000001", "status": "ok", "secondary_damage": "None", "sale_status": "unknown"},
                {"lot_id": "1-88000002", "status": "ok", "secondary_damage": "None", "sale_status": "live"},
                {"lot_id": "1-88000003", "status": "ok", "secondary_damage": "None", "sale_status": "on_approval"},
            ],
        }), encoding="utf-8")
        rep_json = self.tmp / "build_sale_status_json.json"
        self.assertEqual(
            monitor.main(["--repo-root", str(self.tmp), "build", "--search", "audi-q5-2021-2024", "--raw", str(raw_p), "--details", str(det_json), "--out", str(rep_json)]),
            0,
        )
        by_id = {x["lot_id"]: x for x in json.loads(rep_json.read_text(encoding="utf-8"))["passing"]}
        self.assertEqual(by_id["1-88000001"]["sale_status"], "upcoming")
        self.assertEqual(by_id["1-88000002"]["sale_status"], "live")
        self.assertEqual(by_id["1-88000003"]["sale_status"], "on_approval")

        # 2) TSV details with optional `sale_status` column obey the same precedence
        det_tsv = self.tmp / "det_sale_status.tsv"
        det_tsv.write_text(
            "lot_id\tvin\tsecondary_damage\tsale_status\n"
            "1-88000001\tWA1CAAFY5R2000801\tNone\tunknown\n"
            "1-88000002\tWA1CAAFY7R2000802\tNone\tlive\n"
            "1-88000003\tWA1CAAFY9R2000803\tNone\tOn approval\n",
            encoding="utf-8",
        )
        rep_tsv = self.tmp / "build_sale_status_tsv.json"
        self.assertEqual(
            monitor.main(["--repo-root", str(self.tmp), "build", "--search", "audi-q5-2021-2024", "--raw", str(raw_p), "--details", str(det_tsv), "--out", str(rep_tsv)]),
            0,
        )
        by_id_tsv = {x["lot_id"]: x for x in json.loads(rep_tsv.read_text(encoding="utf-8"))["passing"]}
        self.assertEqual(by_id_tsv["1-88000001"]["sale_status"], "upcoming")
        self.assertEqual(by_id_tsv["1-88000002"]["sale_status"], "live")
        self.assertEqual(by_id_tsv["1-88000003"]["sale_status"], "on_approval")

    def test_build_tsv_mileage_spaces_km_suffix_and_detail_odometer_priority(self) -> None:
        raw_tsv = self.tmp / "raw_mileage_prio.tsv"
        raw_tsv.write_text(
            "# all=4 observed_at=2026-12-27T21:30:00Z\n"
            "lot_id\tvin\tyear\thp\tmileage\tseller\tseller_approved\tsale_doc\texport_ok\tlocation\tdamage\tstatus\test\tauction_start\tbid\tbuy_now\tsale_status\n"
            # 1) Space-separated thousands + parenthesized km in raw -> 46k (NOT 0k!)
            "1-89000001\tWA1CAAFY5R2000901\t2024\t261HP\t45 779 mi (73 674 km)\tGeico\tyes\tSalvage (OH)\tyes\tColumbus (OH)\tFront end\tRun and Drive\t$12,000 - $17,000\t2026-12-30 14:30 GMT\t$500\t\tupcoming\n"
            # 2) 75,000 mi (120k km) -> 75k (passes 75k max filter, NOT excluded as mileage_over_max:120k!)
            "1-89000002\tWA1CAAFY7R2000902\t2024\t261HP\t75,000 mi (120k km)\tGeico\tyes\tSalvage (OH)\tyes\tColumbus (OH)\tFront end\tRun and Drive\t$10,000 - $14,000\t2026-12-30 14:30 GMT\t$500\t\tupcoming\n"
            # 3) Coarse 46k in raw overridden by exact odometer in details.tsv -> 45k + Actual
            "1-89000003\tWA1CAAFY9R2000903\t2024\t261HP\t46k miles (74k km)\tGeico\tyes\tSalvage (OH)\tyes\tColumbus (OH)\tFront end\tRun and Drive\t$12,000 - $17,000\t2026-12-30 14:30 GMT\t$500\t\tupcoming\n"
            # 4) Coarse 46k in raw overridden by k-format odometer in details.tsv -> 44k + Actual
            "1-89000004\tWA1CAAFY0R2000904\t2024\t261HP\t46k miles (74k km)\tGeico\tyes\tSalvage (OH)\tyes\tColumbus (OH)\tFront end\tRun and Drive\t$12,000 - $17,000\t2026-12-30 14:30 GMT\t$500\t\tupcoming\n",
            encoding="utf-8",
        )
        det_tsv = self.tmp / "det_mileage_prio.tsv"
        det_tsv.write_text(
            "lot_id\tvin\todometer\tsecondary_damage\n"
            "1-89000001\tWA1CAAFY5R2000901\t\tNone\n"
            "1-89000002\tWA1CAAFY7R2000902\t\tNone\n"
            "1-89000003\tWA1CAAFY9R2000903\t44 600 mi (71 777 km) Actual\tNone\n"
            "1-89000004\tWA1CAAFY0R2000904\t44k mi Actual\tNone\n",
            encoding="utf-8",
        )
        build_out = self.tmp / "build_mileage_prio.json"
        self.assertEqual(
            monitor.main([
                "--repo-root", str(self.tmp), "build", "--search", "audi-q5-2021-2024",
                "--raw", str(raw_tsv), "--details", str(det_tsv), "--out", str(build_out),
            ]),
            0,
        )
        rep = json.loads(build_out.read_text(encoding="utf-8"))
        self.assertEqual(rep["passed_count"], 4)
        self.assertEqual(rep["excluded_by_reason"], {})
        by_id = {x["lot_id"]: x for x in rep["passing"]}

        self.assertEqual(by_id["1-89000001"]["mileage_k"], 46)
        self.assertNotIn("mileage_zero", by_id["1-89000001"]["_meta"]["flags"])

        self.assertEqual(by_id["1-89000002"]["mileage_k"], 75)

        self.assertEqual(by_id["1-89000003"]["mileage_k"], 45)
        self.assertEqual(by_id["1-89000003"]["_meta"]["odometer_status"], "Actual")

        self.assertEqual(by_id["1-89000004"]["mileage_k"], 44)
        self.assertEqual(by_id["1-89000004"]["_meta"]["odometer_status"], "Actual")

        # Also verify item.odometer_mi beats item.mileage_k when detail has no mileage (JSON input)
        raw_json = self.tmp / "raw_mileage_json.json"
        raw_json.write_text(json.dumps({
            "schema_version": 1,
            "status": "ok",
            "search_url": "x",
            "observed_at": "2026-12-27T21:30:00Z",
            "counter_after": 1,
            "lots": [{
                "lot_id": "1-89000005", "vin": "WA1CAAFY2R2000905", "year": 2024, "horsepower": 261,
                "odometer_mi": 44400, "mileage_k": 46,
                "seller": "Geico", "seller_approved": True, "sale_doc": "Salvage (OH)",
                "export_ok": True, "damage": "Front end", "secondary_damage": "None",
                "status": "Run and Drive", "sale_status": "upcoming",
            }],
        }), encoding="utf-8")
        build_json_out = self.tmp / "build_mileage_json.json"
        self.assertEqual(
            monitor.main([
                "--repo-root", str(self.tmp), "build", "--search", "audi-q5-2021-2024",
                "--raw", str(raw_json), "--out", str(build_json_out),
            ]),
            0,
        )
        rep_json = json.loads(build_json_out.read_text(encoding="utf-8"))
        self.assertEqual(rep_json["passing"][0]["mileage_k"], 44)

    def test_details_structural_and_completeness_validation(self) -> None:
        import contextlib
        import io
        from unittest import mock

        # Base raw TSV requiring 2 lots in plan.detail_urls (both new, seller=---)
        raw_tsv = self.tmp / "raw_val.tsv"
        raw_tsv.write_text(
            "# all=2 observed_at=2026-12-27T22:00:00Z\n"
            "lot_id\tvin\tyear\thp\tmileage\tseller\tseller_approved\tsale_doc\texport_ok\tlocation\tdamage\tstatus\test\tauction_start\tbid\tbuy_now\tsale_status\n"
            "1-91000001\tWA1CAAFY5R2001001\t2024\t261HP\t18,000 mi Actual\t---\t?\tSalvage (OH)\tyes\tColumbus (OH)\tFront end\tRun and Drive\t$12,000 - $17,000\t2026-12-30 14:30 GMT\t$500\t\tupcoming\n"
            "1-91000002\tWA1CAAFY7R2001002\t2024\t261HP\t22,000 mi Actual\t---\t?\tSalvage (OH)\tyes\tColumbus (OH)\tRear\tRun and Drive\t$11,000 - $16,000\t2026-12-30 15:00 GMT\t$700\t\tupcoming\n",
            encoding="utf-8",
        )

        # Sanity-check plan.detail_urls requires both lots
        plan_out = self.tmp / "plan_val.json"
        self.assertEqual(
            monitor.main([
                "--repo-root", str(self.tmp), "plan",
                "--search", "audi-q5-2021-2024", "--raw", str(raw_tsv),
                "--vpic-mode", "off", "--out", str(plan_out),
            ]),
            monitor.EXIT_OK,
        )
        plan = json.loads(plan_out.read_text(encoding="utf-8"))
        self.assertEqual([d["lot_id"] for d in plan["detail_urls"]], ["1-91000001", "1-91000002"])

        snap_dir = self.tmp / "snapshots" / "audi-q5-2021-2024"
        initial_snaps = sorted(p.name for p in snap_dir.glob("*.csv"))
        excl_path = self.tmp / "state" / "excluded_lots.json"
        self.assertFalse(excl_path.exists())

        def run_build(det_path: Path, *, write_side_effects: bool = False, raw_path: Path = raw_tsv) -> tuple[int, dict]:
            argv = [
                "--repo-root", str(self.tmp), "build",
                "--search", "audi-q5-2021-2024",
                "--raw", str(raw_path),
                "--details", str(det_path),
                "--vpic-mode", "off",
            ]
            if write_side_effects:
                argv.extend(["--write-snapshot", "--update-cache"])
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = monitor.main(argv)
            return rc, json.loads(buf.getvalue())

        # 1) Spaces instead of Tab -> EXIT_LAYOUT (4), fail-fast before evaluate_lots, no snapshot/cache side effects
        det_spaces = self.tmp / "det_spaces.tsv"
        det_spaces.write_text(
            "lot_id vin seller seller_approved secondary_damage\n"
            "1-91000001 WA1CAAFY5R2001001 Geico yes None\n"
            "1-91000002 WA1CAAFY7R2001002 Geico yes None\n",
            encoding="utf-8",
        )
        with mock.patch.object(monitor, "evaluate_lots", side_effect=AssertionError("evaluate_lots must not run on invalid --details")):
            rc, out = run_build(det_spaces, write_side_effects=True)
        self.assertEqual(rc, monitor.EXIT_LAYOUT)
        self.assertEqual(out["status"], "layout_error")
        self.assertEqual(sorted(p.name for p in snap_dir.glob("*.csv")), initial_snaps)
        self.assertFalse(excl_path.exists())

        # 2) Typo in column name (`sec_damage`) -> EXIT_LAYOUT (4) with `sec_damage` in layout_warnings
        for fname, header in [
            ("det_typo_min.tsv", "lot_id\tvin\tsec_damage\n1-91000001\tWA1CAAFY5R2001001\tNone\n"),
            ("det_typo_full.tsv", "lot_id\tvin\tseller\tsec_damage\n1-91000001\tWA1CAAFY5R2001001\tGeico\tNone\n"),
        ]:
            det_typo = self.tmp / fname
            det_typo.write_text(header, encoding="utf-8")
            rc, out = run_build(det_typo)
            self.assertEqual(rc, monitor.EXIT_LAYOUT, fname)
            self.assertTrue(any("sec_damage" in w for w in out.get("layout_warnings", [])), out)

        # 3) Empty details.tsv (0 bytes & header-only) and empty JSON list -> EXIT_LAYOUT (4)
        det_zero = self.tmp / "det_zero.tsv"
        det_zero.write_text("", encoding="utf-8")
        rc, out = run_build(det_zero)
        self.assertEqual(rc, monitor.EXIT_LAYOUT)

        det_hdr_only = self.tmp / "det_hdr_only.tsv"
        det_hdr_only.write_text("lot_id\tvin\tseller\tsecondary_damage\n", encoding="utf-8")
        rc, out = run_build(det_hdr_only)
        self.assertEqual(rc, monitor.EXIT_LAYOUT)
        self.assertIn("ни одной строки", out["reason"])

        det_empty_json = self.tmp / "det_empty.json"
        det_empty_json.write_text("[]", encoding="utf-8")
        rc, out = run_build(det_empty_json)
        self.assertEqual(rc, monitor.EXIT_LAYOUT)

        det_scalar_json = self.tmp / "det_scalar.json"
        det_scalar_json.write_text('"not-an-object"', encoding="utf-8")
        rc, out = run_build(det_scalar_json)
        self.assertEqual(rc, monitor.EXIT_LAYOUT)

        # 4) Top-level blocked in TSV header and JSON -> EXIT_BLOCKED (3)
        det_blk_tsv = self.tmp / "det_blk.tsv"
        det_blk_tsv.write_text("# status=blocked reason=Cloudflare\n", encoding="utf-8")
        rc, out = run_build(det_blk_tsv)
        self.assertEqual(rc, monitor.EXIT_BLOCKED)
        self.assertEqual(out["status"], "blocked")
        self.assertEqual(out["reason"], "Cloudflare")

        det_blk_json = self.tmp / "det_blk.json"
        det_blk_json.write_text(json.dumps({"status": "blocked", "lots": []}), encoding="utf-8")
        rc, out = run_build(det_blk_json)
        self.assertEqual(rc, monitor.EXIT_BLOCKED)
        self.assertEqual(out["status"], "blocked")

        # Row-level blocked takes priority over an earlier row's layout_error
        det_blk_prio = self.tmp / "det_blk_prio.json"
        det_blk_prio.write_text(json.dumps({
            "schema_version": 1,
            "lots": [
                {"lot_id": "1-91000001", "status": "layout_error", "reason": "broken card"},
                {"lot_id": "1-91000002", "status": "blocked", "reason": "Turnstile challenge"},
            ],
        }), encoding="utf-8")
        rc, out = run_build(det_blk_prio)
        self.assertEqual(rc, monitor.EXIT_BLOCKED)
        self.assertEqual(out["reason"], "Turnstile challenge")

        # 5) Top-level layout_error (and incomplete) in TSV header -> EXIT_LAYOUT (4) / EXIT_INCOMPLETE (2)
        det_le_tsv = self.tmp / "det_le.tsv"
        det_le_tsv.write_text('# status=layout_error reason="DOM changed"\n', encoding="utf-8")
        rc, out = run_build(det_le_tsv)
        self.assertEqual(rc, monitor.EXIT_LAYOUT)
        self.assertEqual(out["reason"], "DOM changed")

        det_inc_tsv = self.tmp / "det_inc.tsv"
        det_inc_tsv.write_text("# status=incomplete reason=Timeout\n", encoding="utf-8")
        rc, out = run_build(det_inc_tsv)
        self.assertEqual(rc, monitor.EXIT_INCOMPLETE)
        self.assertEqual(out["reason"], "Timeout")

        # 6) Shifted columns: lot_id contains VIN, or vin fails VIN_RE -> EXIT_LAYOUT (4)
        det_shift_lid = self.tmp / "det_shift_lid.tsv"
        det_shift_lid.write_text(
            "lot_id\tvin\tseller\tsecondary_damage\n"
            "WA1CAAFY5R2001001\tGeico\tyes\tNone\n",
            encoding="utf-8",
        )
        rc, out = run_build(det_shift_lid)
        self.assertEqual(rc, monitor.EXIT_LAYOUT)

        det_shift_vin = self.tmp / "det_shift_vin.tsv"
        det_shift_vin.write_text(
            "lot_id\tvin\tseller\tsecondary_damage\n"
            "1-91000001\tGeico\tSalvage (OH)\tNone\n",
            encoding="utf-8",
        )
        rc, out = run_build(det_shift_vin)
        self.assertEqual(rc, monitor.EXIT_LAYOUT)

        # 7) Extra tab in TSV row -> EXIT_LAYOUT (4) without AttributeError; duplicate header column -> EXIT_LAYOUT (4)
        det_extra_tab = self.tmp / "det_extra_tab.tsv"
        det_extra_tab.write_text(
            "lot_id\tvin\tseller\tsecondary_damage\n"
            "1-91000001\tWA1CAAFY5R2001001\tGeico\tNone\tEXTRA_COL\n",
            encoding="utf-8",
        )
        rc, out = run_build(det_extra_tab)
        self.assertEqual(rc, monitor.EXIT_LAYOUT)
        self.assertEqual(out["status"], "layout_error")

        det_dup_col = self.tmp / "det_dup_col.tsv"
        det_dup_col.write_text(
            "lot_id\tvin\tsecondary_damage\tsecondary_damage\n"
            "1-91000001\tWA1CAAFY5R2001001\tNone\tNone\n",
            encoding="utf-8",
        )
        rc, out = run_build(det_dup_col)
        self.assertEqual(rc, monitor.EXIT_LAYOUT)

        # 8) row_status=ok with all payload fields empty -> EXIT_LAYOUT (4), while row_status=not_found with empty fields -> EXIT_OK (0)
        det_empty_ok = self.tmp / "det_empty_ok.tsv"
        det_empty_ok.write_text(
            "lot_id\tvin\tseller\tseller_approved\tsale_doc\tsecondary_damage\trow_status\tvehicle_status\n"
            "1-91000001\tWA1CAAFY5R2001001\t\t\t\t\tok\t\n"
            "1-91000002\tWA1CAAFY7R2001002\tGeico\tyes\tSalvage (OH)\tNone\tok\tRun and Drive\n",
            encoding="utf-8",
        )
        rc, out = run_build(det_empty_ok)
        self.assertEqual(rc, monitor.EXIT_LAYOUT)

        det_empty_ok_blank_st = self.tmp / "det_empty_ok_blank_st.tsv"
        det_empty_ok_blank_st.write_text(
            "lot_id\tvin\tseller\tsecondary_damage\trow_status\n"
            "1-91000001\tWA1CAAFY5R2001001\t\t\t\n",
            encoding="utf-8",
        )
        rc, out = run_build(det_empty_ok_blank_st)
        self.assertEqual(rc, monitor.EXIT_LAYOUT)

        det_bad_row_st = self.tmp / "det_bad_row_st.json"
        det_bad_row_st.write_text(json.dumps({
            "schema_version": 1,
            "lots": [{"lot_id": "1-91000001", "status": "weird_status", "seller": "Geico"}],
        }), encoding="utf-8")
        rc, out = run_build(det_bad_row_st)
        self.assertEqual(rc, monitor.EXIT_LAYOUT)

        # 9) Duplicate lot_id in details.tsv -> EXIT_LAYOUT (4)
        det_dup_id = self.tmp / "det_dup_id.tsv"
        det_dup_id.write_text(
            "lot_id\tvin\tseller\tseller_approved\tsecondary_damage\n"
            "1-91000001\tWA1CAAFY5R2001001\tGeico\tyes\tNone\n"
            "1-91000001\tWA1CAAFY5R2001001\tGeico\tyes\tNone\n",
            encoding="utf-8",
        )
        rc, out = run_build(det_dup_id)
        self.assertEqual(rc, monitor.EXIT_LAYOUT)

        # 10) Wrong-search file (zero overlap with --raw) -> EXIT_LAYOUT (4)
        det_other = self.tmp / "det_other.tsv"
        det_other.write_text(
            "lot_id\tvin\tseller\tseller_approved\tsecondary_damage\n"
            "0-99999991\tWA1CAAFY5R2009991\tGeico\tyes\tNone\n",
            encoding="utf-8",
        )
        rc, out = run_build(det_other)
        self.assertEqual(rc, monitor.EXIT_LAYOUT)
        self.assertIn("не совпадает с --raw", out["reason"])

        # 11) Partial coverage (2 required, only 1 in details.tsv — even a dealer that would trigger cache write)
        #     -> EXIT_INCOMPLETE (2) with missing_detail_ids, NO snapshot and NO state/excluded_lots.json written!
        det_partial = self.tmp / "det_partial.tsv"
        det_partial.write_text(
            "lot_id\tvin\tseller\tseller_approved\tsale_doc\texport_ok\tsecondary_damage\tvehicle_status\n"
            "1-91000001\tWA1CAAFY5R2001001\tLone Star Motors\tno\tSalvage (OH)\tyes\tNone\tRun and Drive\n",
            encoding="utf-8",
        )
        rc, out = run_build(det_partial, write_side_effects=True)
        self.assertEqual(rc, monitor.EXIT_INCOMPLETE)
        self.assertEqual(out["status"], "incomplete")
        self.assertEqual(out["missing_detail_ids"], ["1-91000002"])
        self.assertEqual(sorted(p.name for p in snap_dir.glob("*.csv")), initial_snaps)
        self.assertFalse(excl_path.exists())

        # 12) Valid edge cases -> EXIT_OK (0):
        # 12a) row_status=not_found covers missing lot with empty payload fields -> EXIT_OK (0) and excludes 404 lot
        det_mix_404 = self.tmp / "det_mix_404.tsv"
        det_mix_404.write_text(
            "lot_id\tvin\tseller\tseller_approved\tsale_doc\texport_ok\tsecondary_damage\trow_status\tvehicle_status\n"
            "1-91000001\tWA1CAAFY5R2001001\tGeico\tyes\tSalvage (OH)\tyes\tNone\tok\tRun and Drive\n"
            "1-91000002\tWA1CAAFY7R2001002\t\t\t\t\t\tnot_found\t\n",
            encoding="utf-8",
        )
        rc, out = run_build(det_mix_404)
        self.assertEqual(rc, monitor.EXIT_OK)
        self.assertEqual(out["details_not_found"], ["1-91000002"])
        self.assertEqual(out["passed_count"], 1)
        self.assertEqual([x["lot_id"] for x in out["passing"]], ["1-91000001"])
        self.assertEqual(out["excluded_by_reason"].get("detail_not_found"), 1)
        self.assertEqual(out["unverified_sellers"], [])

        # 12b) Bare JSON list `[...]` covering all required lots -> EXIT_OK (0)
        det_bare_list = self.tmp / "det_bare_list.json"
        det_bare_list.write_text(json.dumps([
            {"lot_id": "1-91000001", "status": "ok", "seller": "Geico", "seller_approved": True, "secondary_damage": "None"},
            {"lot_id": "1-91000002", "status": "ok", "seller": "Progressive", "seller_approved": True, "secondary_damage": "None"},
        ]), encoding="utf-8")
        rc, out = run_build(det_bare_list)
        self.assertEqual(rc, monitor.EXIT_OK)
        self.assertEqual(out["passed_count"], 2)

        # 12c) Minimal valid subsets of columns (`lot_id\tvin\tsecondary_damage\tsale_status` and `lot_id\tvin\todometer\tsecondary_damage`)
        raw_insurer_tsv = self.tmp / "raw_val_insurer.tsv"
        raw_insurer_tsv.write_text(
            "# all=1 observed_at=2026-12-27T22:00:00Z\n"
            "lot_id\tvin\tyear\thp\tmileage\tseller\tseller_approved\tsale_doc\texport_ok\tlocation\tdamage\tstatus\test\tauction_start\tbid\tbuy_now\tsale_status\n"
            "1-91000003\tWA1CAAFY9R2001003\t2024\t261HP\t18k\tGeico\tyes\tSalvage (OH)\tyes\tColumbus (OH)\tFront end\tRun and Drive\t$12,000 - $17,000\t2026-12-30 14:30 GMT\t$500\t\tupcoming\n",
            encoding="utf-8",
        )
        det_sub1 = self.tmp / "det_sub1.tsv"
        det_sub1.write_text(
            "lot_id\tvin\tsecondary_damage\tsale_status\n"
            "1-91000003\tWA1CAAFY9R2001003\tNone\tlive\n",
            encoding="utf-8",
        )
        rc, out = run_build(det_sub1, raw_path=raw_insurer_tsv)
        self.assertEqual(rc, monitor.EXIT_OK)
        self.assertEqual(out["passing"][0]["sale_status"], "live")

        det_sub2 = self.tmp / "det_sub2.tsv"
        det_sub2.write_text(
            "lot_id\tvin\todometer\tsecondary_damage\n"
            "1-91000003\tWA1CAAFY9R2001003\t17,400 mi Actual\tNone\n",
            encoding="utf-8",
        )
        rc, out = run_build(det_sub2, raw_path=raw_insurer_tsv)
        self.assertEqual(rc, monitor.EXIT_OK)
        self.assertEqual(out["passing"][0]["mileage_k"], 17)

    def test_loaders_stress_case_insensitivity_vehicle_status_bom_and_malformed_json(self) -> None:
        import contextlib
        import io

        raw_tsv = self.tmp / "raw_stress.tsv"
        raw_tsv.write_text(
            "# all=1 observed_at=2026-12-27T23:00:00Z\n"
            "lot_id\tvin\tyear\thp\tmileage\tseller\tseller_approved\tsale_doc\texport_ok\tlocation\tdamage\tstatus\test\tauction_start\tbid\tbuy_now\tsale_status\n"
            "1-92000001\tWA1CAAFY5R2002001\t2024\t261HP\t18,000 mi Actual\t---\t?\tSalvage (OH)\tyes\tColumbus (OH)\tFront end\tStationary\t$12,000 - $17,000\t2026-12-30 14:30 GMT\t$500\t\tupcoming\n",
            encoding="utf-8",
        )

        def run_cli(subcmd: str, raw_path: Path, det_path: Path | None = None) -> tuple[int, dict]:
            argv = [
                "--repo-root", str(self.tmp), subcmd,
                "--search", "audi-q5-2021-2024",
                "--raw", str(raw_path),
                "--vpic-mode", "off",
            ]
            if det_path is not None:
                argv.extend(["--details", str(det_path)])
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = monitor.main(argv)
            return rc, json.loads(buf.getvalue())

        # 1) Case-insensitive control statuses in details TSV (`row_status`)/JSON (`status`) and raw TSV/JSON
        det_nf_upper = self.tmp / "det_nf_upper.tsv"
        det_nf_upper.write_text(
            "lot_id\tvin\tseller\tseller_approved\tsale_doc\tsecondary_damage\trow_status\n"
            "1-92000001\tWA1CAAFY5R2002001\t\t\t\t\tNOT_FOUND\n",
            encoding="utf-8",
        )
        loaded_nf_upper = monitor_io.load_raw_details_input(det_nf_upper)
        self.assertEqual(len(loaded_nf_upper["lots"]), 1)
        self.assertEqual(loaded_nf_upper["lots"][0]["status"], "not_found")
        self.assertNotIn("vehicle_status", loaded_nf_upper["lots"][0])

        rc, out = run_cli("build", raw_tsv, det_nf_upper)
        self.assertEqual(rc, monitor.EXIT_OK)
        self.assertEqual(out["details_not_found"], ["1-92000001"])
        self.assertEqual(out["passed_count"], 0)
        self.assertEqual(out["excluded_by_reason"].get("detail_not_found"), 1)

        det_blk_row_upper = self.tmp / "det_blk_row_upper.tsv"
        det_blk_row_upper.write_text(
            "lot_id\tvin\tseller\tsecondary_damage\trow_status\n"
            "1-92000001\tWA1CAAFY5R2002001\t\t\tBLOCKED\n",
            encoding="utf-8",
        )
        rc, out = run_cli("build", raw_tsv, det_blk_row_upper)
        self.assertEqual(rc, monitor.EXIT_BLOCKED)
        self.assertEqual(out["status"], "blocked")

        det_blk_hdr_upper = self.tmp / "det_blk_hdr_upper.tsv"
        det_blk_hdr_upper.write_text("# status=BLOCKED reason=Cloudflare\n", encoding="utf-8")
        rc, out = run_cli("build", raw_tsv, det_blk_hdr_upper)
        self.assertEqual(rc, monitor.EXIT_BLOCKED)
        self.assertEqual(out["reason"], "Cloudflare")

        det_le_mixed = self.tmp / "det_le_mixed.tsv"
        det_le_mixed.write_text(
            "lot_id\tvin\tseller\tsecondary_damage\trow_status\n"
            "1-92000001\tWA1CAAFY5R2002001\t\t\tLayout_Error\n",
            encoding="utf-8",
        )
        rc, out = run_cli("build", raw_tsv, det_le_mixed)
        self.assertEqual(rc, monitor.EXIT_LAYOUT)
        self.assertEqual(out["status"], "layout_error")

        det_json_nf = self.tmp / "det_json_nf.json"
        det_json_nf.write_text(json.dumps({
            "schema_version": 1,
            "lots": [{"lot_id": "1-92000001", "status": "NOT_FOUND"}],
        }), encoding="utf-8")
        rc, out = run_cli("build", raw_tsv, det_json_nf)
        self.assertEqual(rc, monitor.EXIT_OK)
        self.assertEqual(out["details_not_found"], ["1-92000001"])
        self.assertEqual(out["passed_count"], 0)
        self.assertEqual(out["excluded_by_reason"].get("detail_not_found"), 1)

        det_json_blk = self.tmp / "det_json_blk.json"
        det_json_blk.write_text(json.dumps({
            "schema_version": 1,
            "lots": [{"lot_id": "1-92000001", "status": "BLOCKED", "reason": "CF"}],
        }), encoding="utf-8")
        rc, out = run_cli("build", raw_tsv, det_json_blk)
        self.assertEqual(rc, monitor.EXIT_BLOCKED)
        self.assertEqual(out["reason"], "CF")

        det_json_weird = self.tmp / "det_json_weird.json"
        det_json_weird.write_text(json.dumps({
            "schema_version": 1,
            "lots": [{"lot_id": "1-92000001", "status": "weird_status", "seller": "Geico"}],
        }), encoding="utf-8")
        rc, out = run_cli("build", raw_tsv, det_json_weird)
        self.assertEqual(rc, monitor.EXIT_LAYOUT)

        raw_blk_upper = self.tmp / "raw_blk_upper.tsv"
        raw_blk_upper.write_text("# status=BLOCKED reason=Cloudflare\n", encoding="utf-8")
        for subcmd in ("plan", "build"):
            rc, out = run_cli(subcmd, raw_blk_upper)
            self.assertEqual(rc, monitor.EXIT_BLOCKED, subcmd)
            self.assertEqual(out["status"], "blocked", subcmd)
            self.assertEqual(out["reason"], "Cloudflare", subcmd)

        # 2) Explicit separation of `row_status` and `vehicle_status` in details.tsv (deprecated `status` rejected)
        det_row_and_vs = self.tmp / "det_row_and_vs.tsv"
        det_row_and_vs.write_text(
            "lot_id\tvin\tseller\tseller_approved\tsale_doc\tsecondary_damage\trow_status\tvehicle_status\n"
            "1-92000001\tWA1CAAFY5R2002001\tGeico\tyes\tSalvage (OH)\tNone\tok\tRun and Drive\n",
            encoding="utf-8",
        )
        rc, out = run_cli("build", raw_tsv, det_row_and_vs)
        self.assertEqual(rc, monitor.EXIT_OK)
        self.assertEqual(out["passing"][0]["status"], "Run and Drive")

        det_legacy_status_col = self.tmp / "det_legacy_status_col.tsv"
        det_legacy_status_col.write_text(
            "lot_id\tvin\tseller\tseller_approved\tsale_doc\tsecondary_damage\tvehicle_status\tstatus\n"
            "1-92000001\tWA1CAAFY5R2002001\tGeico\tyes\tSalvage (OH)\tNone\tEnhanced Vehicles\tRun and Drive\n",
            encoding="utf-8",
        )
        rc, out = run_cli("build", raw_tsv, det_legacy_status_col)
        self.assertEqual(rc, monitor.EXIT_LAYOUT)
        self.assertEqual(out["status"], "layout_error")
        self.assertIn("row_status", out["reason"])
        self.assertIn("vehicle_status", out["reason"])

        # 3) UTF-8 with BOM (\ufeff) in both raw.tsv and details.tsv -> EXIT_OK (0)
        raw_bom = self.tmp / "raw_bom.tsv"
        raw_bom.write_text(
            "# all=1 observed_at=2026-12-27T23:00:00Z\n"
            "lot_id\tvin\tyear\thp\tmileage\tseller\tseller_approved\tsale_doc\texport_ok\tlocation\tdamage\tstatus\test\tauction_start\tbid\tbuy_now\tsale_status\n"
            "1-92000001\tWA1CAAFY5R2002001\t2024\t261HP\t18,000 mi Actual\t---\t?\tSalvage (OH)\tyes\tColumbus (OH)\tFront end\tRun and Drive\t$12,000 - $17,000\t2026-12-30 14:30 GMT\t$500\t\tupcoming\n",
            encoding="utf-8-sig",
        )
        det_bom = self.tmp / "det_bom.tsv"
        det_bom.write_text(
            "lot_id\tvin\tseller\tseller_approved\tsale_doc\tsecondary_damage\tvehicle_status\n"
            "1-92000001\tWA1CAAFY5R2002001\tGeico\tyes\tSalvage (OH)\tNone\tRun and Drive\n",
            encoding="utf-8-sig",
        )
        rc_plan, out_plan = run_cli("plan", raw_bom)
        self.assertEqual(rc_plan, monitor.EXIT_OK)
        self.assertEqual([d["lot_id"] for d in out_plan["detail_urls"]], ["1-92000001"])

        rc_build, out_build = run_cli("build", raw_bom, det_bom)
        self.assertEqual(rc_build, monitor.EXIT_OK)
        self.assertEqual(out_build["passed_count"], 1)

        # 4) Broken / empty / non-object JSON in --details and --raw -> EXIT_LAYOUT (4) with valid JSON stdout
        det_broken = self.tmp / "det_broken.json"
        det_broken.write_text("{not valid json", encoding="utf-8")
        rc, out = run_cli("build", raw_tsv, det_broken)
        self.assertEqual(rc, monitor.EXIT_LAYOUT)
        self.assertEqual(out["status"], "layout_error")
        self.assertTrue(out.get("layout_warnings"))

        det_empty = self.tmp / "det_empty_str.json"
        det_empty.write_text("", encoding="utf-8")
        rc, out = run_cli("build", raw_tsv, det_empty)
        self.assertEqual(rc, monitor.EXIT_LAYOUT)
        self.assertEqual(out["status"], "layout_error")
        self.assertTrue(out.get("layout_warnings"))

        raw_broken = self.tmp / "raw_broken.json"
        raw_broken.write_text("{bad", encoding="utf-8")
        raw_empty = self.tmp / "raw_empty.json"
        raw_empty.write_text("", encoding="utf-8")
        raw_list = self.tmp / "raw_list.json"
        raw_list.write_text("[]", encoding="utf-8")
        raw_scalar = self.tmp / "raw_scalar.json"
        raw_scalar.write_text('"str"', encoding="utf-8")

        for bad_raw in (raw_broken, raw_empty, raw_list, raw_scalar):
            for subcmd in ("plan", "build"):
                rc, out = run_cli(subcmd, bad_raw)
                self.assertEqual(rc, monitor.EXIT_LAYOUT, f"{subcmd} on {bad_raw.name}")
                self.assertEqual(out["status"], "layout_error", f"{subcmd} on {bad_raw.name}")
                self.assertTrue(out.get("layout_warnings"), f"{subcmd} on {bad_raw.name}")

    def test_raw_search_tsv_structural_validation_and_error_status_m1(self) -> None:
        import contextlib
        import io
        from unittest import mock

        snap_dir = self.tmp / "snapshots" / "audi-q5-2021-2024"
        initial_snaps = sorted(p.name for p in snap_dir.glob("*.csv"))
        excl_path = self.tmp / "state" / "excluded_lots.json"
        self.assertFalse(excl_path.exists())

        def run_raw(
            subcmd: str,
            raw_path: Path,
            *,
            write_side_effects: bool = False,
            det_path: Path | None = None,
            allow_incomplete_details: bool = False,
        ) -> tuple[int, dict]:
            argv = [
                "--repo-root", str(self.tmp), subcmd,
                "--search", "audi-q5-2021-2024",
                "--raw", str(raw_path),
                "--vpic-mode", "off",
            ]
            if subcmd == "build":
                if det_path is not None:
                    argv.extend(["--details", str(det_path)])
                if allow_incomplete_details:
                    argv.append("--allow-incomplete-details")
                if write_side_effects:
                    argv.extend(["--write-snapshot", "--update-cache"])
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = monitor.main(argv)
            return rc, json.loads(buf.getvalue())

        # 1) Typo in raw.tsv header (`dmg` instead of `damage` with Water/Flood, and `seller_ok` instead of `seller_approved`)
        raw_typo_dmg = self.tmp / "raw_typo_dmg.tsv"
        raw_typo_dmg.write_text(
            "# all=1 observed_at=2026-12-28T06:00:00Z\n"
            "lot_id\tvin\tyear\thp\tmileage\tseller\tseller_approved\tsale_doc\texport_ok\tdmg\tstatus\n"
            "1-93000001\tWA1CAAFY5R2003001\t2024\t261HP\t18,000 mi Actual\tGeico\tyes\tSalvage (OH)\tyes\tWater/Flood\tRun and Drive\n",
            encoding="utf-8",
        )
        raw_typo_seller = self.tmp / "raw_typo_seller.tsv"
        raw_typo_seller.write_text(
            "# all=1 observed_at=2026-12-28T06:00:00Z\n"
            "lot_id\tvin\tmileage\tseller\tseller_ok\tsale_doc\tdamage\n"
            "1-93000001\tWA1CAAFY5R2003001\t18,000 mi Actual\tGeico\tno\tSalvage (OH)\tFront end\n",
            encoding="utf-8",
        )
        for bad_path, bad_col in [(raw_typo_dmg, "dmg"), (raw_typo_seller, "seller_ok")]:
            for subcmd in ("plan", "build"):
                with mock.patch.object(monitor, "evaluate_lots", side_effect=AssertionError("evaluate_lots must not run on invalid --raw")):
                    rc, out = run_raw(subcmd, bad_path, write_side_effects=True)
                self.assertEqual(rc, monitor.EXIT_LAYOUT, f"{subcmd} on {bad_path.name}")
                self.assertEqual(out["status"], "layout_error", f"{subcmd} on {bad_path.name}")
                self.assertEqual(out["exit_code"], monitor.EXIT_LAYOUT)
                self.assertTrue(any(bad_col in w for w in out.get("layout_warnings", [])), out)
                self.assertEqual(sorted(p.name for p in snap_dir.glob("*.csv")), initial_snaps)
                self.assertFalse(excl_path.exists())

        # Missing required column + unknown column (len(tsv_cols) > 1) reports both in layout_warnings
        raw_miss_and_typo = self.tmp / "raw_miss_typo.tsv"
        raw_miss_and_typo.write_text(
            "# all=1 observed_at=2026-12-28T06:00:00Z\n"
            "lot_id\tvin\tdmg\n"
            "1-93000001\tWA1CAAFY5R2003001\tFront end\n",
            encoding="utf-8",
        )
        rc, out = run_raw("plan", raw_miss_and_typo)
        self.assertEqual(rc, monitor.EXIT_LAYOUT)
        self.assertEqual(out["status"], "layout_error")
        self.assertTrue(any("dmg" in w for w in out.get("layout_warnings", [])), out)

        # 2) Duplicate column names in raw.tsv header (`status` and `damage`)
        for fname, hdr, row, dup_col in [
            (
                "raw_dup_status.tsv",
                "lot_id\tvin\tmileage\tseller\tseller_approved\tsale_doc\tstatus\tstatus",
                "1-93000001\tWA1CAAFY5R2003001\t18,000 mi Actual\tGeico\tyes\tSalvage (OH)\tStationary\tRun and Drive",
                "status",
            ),
            (
                "raw_dup_damage.tsv",
                "lot_id\tvin\tmileage\tseller\tseller_approved\tsale_doc\tdamage\tdamage",
                "1-93000001\tWA1CAAFY5R2003001\t18,000 mi Actual\tGeico\tyes\tSalvage (OH)\tWater/Flood\tFront end",
                "damage",
            ),
        ]:
            p = self.tmp / fname
            p.write_text(f"# all=1 observed_at=2026-12-28T06:00:00Z\n{hdr}\n{row}\n", encoding="utf-8")
            for subcmd in ("plan", "build"):
                with mock.patch.object(monitor, "evaluate_lots", side_effect=AssertionError("evaluate_lots must not run")):
                    rc, out = run_raw(subcmd, p, write_side_effects=True)
                self.assertEqual(rc, monitor.EXIT_LAYOUT, f"{subcmd} on {fname}")
                self.assertEqual(out["status"], "layout_error", f"{subcmd} on {fname}")
                self.assertTrue(any(dup_col in w for w in out.get("layout_warnings", [])), out)
                self.assertEqual(sorted(p.name for p in snap_dir.glob("*.csv")), initial_snaps)

        # 3) Empty column name in raw.tsv header (double Tab and trailing Tab)
        for fname, hdr, row in [
            (
                "raw_double_tab_hdr.tsv",
                "lot_id\t\tvin\tmileage\tseller\tseller_approved\tsale_doc",
                "1-93000001\t\tWA1CAAFY5R2003001\t18,000 mi Actual\tGeico\tyes\tSalvage (OH)",
            ),
            (
                "raw_trailing_tab_hdr.tsv",
                "lot_id\tvin\tmileage\tseller\tseller_approved\tsale_doc\t",
                "1-93000001\tWA1CAAFY5R2003001\t18,000 mi Actual\tGeico\tyes\tSalvage (OH)\t",
            ),
        ]:
            p = self.tmp / fname
            p.write_text(f"# all=1 observed_at=2026-12-28T06:00:00Z\n{hdr}\n{row}\n", encoding="utf-8")
            for subcmd in ("plan", "build"):
                with mock.patch.object(monitor, "evaluate_lots", side_effect=AssertionError("evaluate_lots must not run")):
                    rc, out = run_raw(subcmd, p, write_side_effects=True)
                self.assertEqual(rc, monitor.EXIT_LAYOUT, f"{subcmd} on {fname}")
                self.assertEqual(out["status"], "layout_error", f"{subcmd} on {fname}")
                self.assertTrue(out.get("layout_warnings"), out)
                self.assertEqual(sorted(p.name for p in snap_dir.glob("*.csv")), initial_snaps)

        # 4) Extra Tab in data row shifting `Water/Flood` past valid `lot_id`/`vin`/`mileage`
        raw_extra_tab = self.tmp / "raw_extra_tab.tsv"
        raw_extra_tab.write_text(
            "# all=2 observed_at=2026-12-28T06:00:00Z\n"
            "lot_id\tvin\tmileage\tseller\tseller_approved\tsale_doc\tdamage\n"
            "1-93000001\tWA1CAAFY5R2003001\t18,000 mi Actual\tGeico\tyes\tSalvage (OH)\tFront end\n"
            "1-93000002\tWA1CAAFY7R2003002\t19,000 mi Actual\tGeico\tyes\tSalvage (OH)\tCollision\tWater/Flood\n",
            encoding="utf-8",
        )
        for subcmd in ("plan", "build"):
            with mock.patch.object(monitor, "evaluate_lots", side_effect=AssertionError("evaluate_lots must not run")):
                rc, out = run_raw(subcmd, raw_extra_tab, write_side_effects=True)
            self.assertEqual(rc, monitor.EXIT_LAYOUT, subcmd)
            self.assertEqual(out["status"], "layout_error", subcmd)
            self.assertEqual(len(out["layout_warnings"]), 1, out)  # no duplicated extra-tab warning
            self.assertIn("3", out["layout_warnings"][0])
            self.assertEqual(sorted(p.name for p in snap_dir.glob("*.csv")), initial_snaps)
            self.assertFalse(excl_path.exists())

        # 5) M1 verification across ALL `--raw` error categories (never `"status": "ok"` when exit_code != 0)
        # 5a) EXIT_LAYOUT (4): spaces instead of Tab, broken lot_id, broken vin, explicit layout_error with empty layout_warnings
        raw_spaces = self.tmp / "raw_m1_spaces.tsv"
        raw_spaces.write_text(
            "# all=1 observed_at=2026-12-28T06:00:00Z\n"
            "lot_id vin mileage seller seller_approved sale_doc\n"
            "1-93000001 WA1CAAFY5R2003001 18k Geico yes Salvage\n",
            encoding="utf-8",
        )
        raw_bad_vin = self.tmp / "raw_m1_bad_vin.tsv"
        raw_bad_vin.write_text(
            "# all=2 observed_at=2026-12-28T06:00:00Z\n"
            "lot_id\tvin\tmileage\tseller\tseller_approved\tsale_doc\n"
            "1-93000001\tNOTAVIN\t18k\tGeico\tyes\tSalvage (OH)\n"
            "1-93000002\tNOTAVIN\t20k\tGeico\tyes\tSalvage (OH)\n",
            encoding="utf-8",
        )
        raw_bad_id = self.tmp / "raw_m1_bad_id.tsv"
        raw_bad_id.write_text(
            "# all=2 observed_at=2026-12-28T06:00:00Z\n"
            "lot_id\tvin\tmileage\tseller\tseller_approved\tsale_doc\n"
            "BADID1\tWA1CAAFY5R2003001\t18k\tGeico\tyes\tSalvage (OH)\n"
            "BADID2\tWA1CAAFY7R2003002\t20k\tGeico\tyes\tSalvage (OH)\n",
            encoding="utf-8",
        )
        raw_le_hdr = self.tmp / "raw_m1_le_hdr.tsv"
        raw_le_hdr.write_text('# status=layout_error reason="Card DOM changed"\n', encoding="utf-8")
        raw_le_json_empty_lw = self.tmp / "raw_m1_le_empty_lw.json"
        raw_le_json_empty_lw.write_text(
            json.dumps({"schema_version": 1, "status": "layout_error", "reason": "Empty LW", "layout_warnings": [], "lots": []}),
            encoding="utf-8",
        )
        for p in (raw_spaces, raw_bad_vin, raw_bad_id, raw_le_hdr, raw_le_json_empty_lw):
            for subcmd in ("plan", "build"):
                rc, out = run_raw(subcmd, p)
                self.assertEqual(rc, monitor.EXIT_LAYOUT, f"{subcmd} on {p.name}")
                self.assertEqual(out["status"], "layout_error", f"{subcmd} on {p.name}")
                self.assertTrue(out.get("layout_warnings"), f"{subcmd} on {p.name}")

        # 5b) EXIT_INCOMPLETE (2): missing `# all=<N>` and unique-count mismatch with `All (N)` -> status == "incomplete"
        raw_no_all = self.tmp / "raw_m1_no_all.tsv"
        raw_no_all.write_text(
            "lot_id\tvin\tmileage\tseller\tseller_approved\tsale_doc\n"
            "1-93000001\tWA1CAAFY5R2003001\t18k\tGeico\tyes\tSalvage (OH)\n",
            encoding="utf-8",
        )
        raw_count_mismatch = self.tmp / "raw_m1_mismatch.tsv"
        raw_count_mismatch.write_text(
            "# all=3 observed_at=2026-12-28T06:00:00Z\n"
            "lot_id\tvin\tmileage\tseller\tseller_approved\tsale_doc\n"
            "1-93000001\tWA1CAAFY5R2003001\t18k\tGeico\tyes\tSalvage (OH)\n",
            encoding="utf-8",
        )
        for p in (raw_no_all, raw_count_mismatch):
            for subcmd in ("plan", "build"):
                rc, out = run_raw(subcmd, p, write_side_effects=True)
                self.assertEqual(rc, monitor.EXIT_INCOMPLETE, f"{subcmd} on {p.name}")
                self.assertEqual(out["status"], "incomplete", f"{subcmd} on {p.name}")
                self.assertEqual(out["exit_code"], monitor.EXIT_INCOMPLETE)
                self.assertEqual(sorted(p.name for p in snap_dir.glob("*.csv")), initial_snaps)

        # 5c) EXIT_BLOCKED (3): `# status=blocked` -> status == "blocked"
        raw_blocked = self.tmp / "raw_m1_blocked.tsv"
        raw_blocked.write_text("# status=blocked reason=Cloudflare\n", encoding="utf-8")
        for subcmd in ("plan", "build"):
            rc, out = run_raw(subcmd, raw_blocked)
            self.assertEqual(rc, monitor.EXIT_BLOCKED, subcmd)
            self.assertEqual(out["status"], "blocked", subcmd)
            self.assertEqual(out["reason"], "Cloudflare", subcmd)

        # 6) Valid cases remain EXIT_OK (0):
        # 6a) `# all=0` with valid header -> EXIT_OK (while `# all=0` with unknown column -> EXIT_LAYOUT)
        raw_zero_ok = self.tmp / "raw_zero_ok.tsv"
        raw_zero_ok.write_text(
            "# all=0 observed_at=2026-12-28T06:00:00Z\n"
            "lot_id\tvin\tyear\thp\tmileage\tseller\tseller_approved\tsale_doc\texport_ok\tlocation\tdamage\tstatus\test\tauction_start\tbid\tbuy_now\tsale_status\turl\n",
            encoding="utf-8",
        )
        for subcmd in ("plan", "build"):
            rc, out = run_raw(subcmd, raw_zero_ok)
            self.assertEqual(rc, monitor.EXIT_OK, subcmd)
            self.assertEqual(out["status"], "ok", subcmd)

        raw_zero_typo = self.tmp / "raw_zero_typo.tsv"
        raw_zero_typo.write_text(
            "# all=0 observed_at=2026-12-28T06:00:00Z\n"
            "lot_id\tvin\tmileage\tdmg\n",
            encoding="utf-8",
        )
        rc, out = run_raw("plan", raw_zero_typo)
        self.assertEqual(rc, monitor.EXIT_LAYOUT)
        self.assertEqual(out["status"], "layout_error")

        # 6b) Valid raw.tsv with ALL 18 MONITOR.md columns -> EXIT_OK (0) (build uses --allow-incomplete-details as header-format test)
        raw_all_monitor_cols = self.tmp / "raw_all_monitor_cols.tsv"
        raw_all_monitor_cols.write_text(
            "# all=1 observed_at=2026-12-28T06:00:00Z\n"
            "lot_id\tvin\tyear\thp\tmileage\tseller\tseller_approved\tsale_doc\texport_ok\tlocation\tdamage\tstatus\test\tauction_start\tbid\tbuy_now\tsale_status\turl\n"
            "1-93000010\tWA1CAAFY5R2003010\t2024\t261HP\t18,400 mi Actual\tGeico\tyes\tSalvage (OH)\tyes\tColumbus (OH)\tCollision | Front end\tRun and Drive\t$12,000 - $17,000\t2026-12-30 14:30 GMT\t$500\t$15,000\tupcoming\thttps://bid.cars/en/lot/1-93000010\n",
            encoding="utf-8",
        )
        for subcmd in ("plan", "build"):
            rc, out = run_raw(subcmd, raw_all_monitor_cols, allow_incomplete_details=(subcmd == "build"))
            self.assertEqual(rc, monitor.EXIT_OK, subcmd)
            self.assertEqual(out["status"], "ok", subcmd)

        # 6c) Valid raw.tsv with canonical schema/normalizer aliases -> EXIT_OK (0)
        raw_canonical_aliases = self.tmp / "raw_canonical_aliases.tsv"
        raw_canonical_aliases.write_text(
            "# all=1 observed_at=2026-12-28T06:00:00Z\n"
            "lot_id\tauction\ttitle\tyear\tvin\thorsepower\todometer_mi\tmileage_k\todometer_status\tseller\tseller_approved\tsale_doc\texport_ok\tlocation\tloss_type\tprimary_damage\tdamage\tsecondary_damage\tvehicle_status\tstatus\test_min_usd\test_max_usd\tauction_start_gmt\tauction_start_raw\tcurrent_bid_usd\tbuy_now_usd\tsale_status\tairbags\tkeys\turl\n"
            "1-93000011\tCopart\t2024 Audi Q5\t2024\tWA1CAAFY7R2003011\t261\t18400\t18\tActual\tGeico\tyes\tSalvage (OH)\tyes\tColumbus (OH)\tCollision\tFront end\tFront end\tNone\tRun and Drive\tRun and Drive\t12000\t17000\t2026-12-30 14:30\tDec 30, 2026 14:30 GMT\t500\t15000\tupcoming\tIntact\tPresent\thttps://bid.cars/en/lot/1-93000011\n",
            encoding="utf-8",
        )
        for subcmd in ("plan", "build"):
            rc, out = run_raw(subcmd, raw_canonical_aliases)
            self.assertEqual(rc, monitor.EXIT_OK, subcmd)
            self.assertEqual(out["status"], "ok", subcmd)

    def test_secondary_checked_backfill_and_incomplete_secondary_guard(self) -> None:
        import contextlib
        import io

        sec_open_q = "Вторичное повреждение не проверено (rules/common.md, разд. 3)."
        snap_dir = self.tmp / "snapshots" / "audi-q5-2021-2024"
        initial_snaps = sorted(p.name for p in snap_dir.glob("*.csv"))
        excl_path = self.tmp / "state" / "excluded_lots.json"
        self.assertFalse(excl_path.exists())

        def seed_lot(
            *,
            lot_id: str,
            vin: str,
            year: int = 2024,
            trim: str = "Prestige",
            decision: str = "watching",
            decision_reason: str | None = None,
            auction_state: str = "upcoming",
            secondary_checked: bool = False,
            secondary_damage: str | None = None,
            seller: str = "Arbella Insurance Company",
            seller_approved: bool | None = True,
            seller_status: str = "insurer",
        ) -> None:
            v = {
                "schema_version": 3,
                "entity": "vehicle",
                "vin": vin,
                "line": "audi-q5-2021-2024",
                "vehicle": {
                    "make": "Audi",
                    "model": "Q5",
                    "year": year,
                    "manufacture_year": None,
                    "manufacture_date_raw": None,
                    "trim": trim,
                    "engine": "45 TFSI",
                    "body": "SUV",
                    "drive": "AWD",
                    "confirmed_packages": [],
                    "window_sticker_source": None,
                    "first_seen_at": "2026-12-22T07:06:00Z",
                },
                "provenance": {},
                "external_history_rounds": [],
            }
            open_qs = [] if secondary_checked else [sec_open_q]
            l = {
                "schema_version": 3,
                "entity": "lot",
                "lot_id": lot_id,
                "vin": vin,
                "line": "audi-q5-2021-2024",
                "platform": "IAAI" if lot_id.startswith("0-") else "Copart",
                "url": f"https://bid.cars/en/lot/{lot_id}",
                "first_seen_at": "2026-12-22T07:06:00Z",
                "last_seen_at": "2026-12-22T07:06:00Z",
                "first_snapshot": "snapshots/audi-q5-2021-2024/2026-12-22T0706Z.csv",
                "auction_state": auction_state,
                "decision": decision,
                "decision_reason": decision_reason,
                "decision_at": None,
                "v_limit_usd": None,
                "counteroffer_usd": None,
                "listing": {
                    "mileage_k": 15,
                    "mileage_conf": 100,
                    "odometer_status": "Actual",
                    "seller": seller,
                    "seller_approved": seller_approved,
                    "seller_status": seller_status,
                    "sale_doc": "Salvage (MA)",
                    "export_ok": True,
                    "location": "Boston (MA)",
                    "damage": "Front end",
                    "secondary_damage": secondary_damage,
                    "secondary_checked": secondary_checked,
                    "vehicle_status": "Run and Drive",
                    "airbags": "Intact",
                    "keys": "Present",
                    "est_min_usd": 12000,
                    "est_max_usd": 18000,
                    "auction_start_gmt": "2026-12-30 14:30",
                    "current_bid_usd": 0,
                    "buy_now_usd": None,
                    "open_questions": open_qs,
                },
                "media": None,
                "history": None,
                "repair": None,
                "value": None,
            }
            reg.save_vehicle_card(self.tmp, v, [l])
            reg.save_lot_card(self.tmp, l, v, sibling_lots=[l])

        def run_cli(
            subcmd: str,
            raw_path: Path,
            *,
            det_path: Path | None = None,
            write_side_effects: bool = False,
            out_path: Path | None = None,
        ) -> tuple[int, dict]:
            argv = [
                "--repo-root", str(self.tmp), subcmd,
                "--search", "audi-q5-2021-2024",
                "--raw", str(raw_path),
                "--vpic-mode", "off",
            ]
            if subcmd == "build":
                if det_path is not None:
                    argv.extend(["--details", str(det_path)])
                if write_side_effects:
                    argv.extend(["--write-snapshot", "--update-cache"])
            if out_path is not None:
                argv.extend(["--out", str(out_path)])
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = monitor.main(argv)
            return rc, json.loads(buf.getvalue())

        # Prepare existing registry cards with secondary_checked=False:
        #   - 0-46616776 (watching, upcoming) -> MUST be re-checked
        #   - 0-46473155 (new, upcoming)      -> MUST be re-checked
        #   - 1-70783406 (rejected, upcoming) -> MUST NOT be re-checked
        vehs_init = reg.load_all_vehicles(self.tmp)
        lots_init = reg.load_all_lots(self.tmp)
        for lid in ("0-46616776", "0-46473155", "1-70783406"):
            lobj = lots_init[lid]
            lobj["listing"]["secondary_checked"] = False
            lobj["listing"]["secondary_damage"] = None
            lobj["listing"]["open_questions"] = [sec_open_q]
            reg.save_lot_card(self.tmp, lobj, vehs_init[lobj["vin"]], sibling_lots=[lobj])

        # Seed final lots (sold & won) with secondary_checked=False -> MUST NOT be re-checked
        seed_lot(lot_id="1-94000001", vin="WA1CAAFY5R2004001", decision="watching", auction_state="sold", secondary_checked=False)
        seed_lot(lot_id="1-94000002", vin="WA1CAAFY7R2004002", decision="bidding", auction_state="won", secondary_checked=False)
        # Seed existing lot with secondary_checked=True and seller_status=unverified (for scenario 4b)
        seed_lot(
            lot_id="1-94000003", vin="WA1CAAFY9R2004003", decision="watching", auction_state="upcoming",
            secondary_checked=True, secondary_damage="None",
            seller="---", seller_approved=None, seller_status="unverified",
        )
        # Seed existing lots for anti-loop scenario 5 (secondary_checked=False; one insurer, one unverified seller)
        seed_lot(lot_id="1-94000004", vin="WA1CAAFY0R2004004", decision="watching", auction_state="upcoming", secondary_checked=False)
        seed_lot(
            lot_id="1-94000005", vin="WA1CAAFY2R2004005", decision="new", auction_state="upcoming",
            secondary_checked=False, seller="---", seller_approved=None, seller_status="unverified",
        )

        # --- Scenarios 1 & 2: plan selects active non-rejected non-final unchecked lots and skips rejected/sold/won ---
        raw_backfill = self.tmp / "raw_h2_backfill.tsv"
        raw_backfill.write_text(
            "# all=5 observed_at=2026-12-28T07:00:00Z\n"
            "lot_id\tvin\tyear\thp\tmileage\tseller\tseller_approved\tsale_doc\texport_ok\tlocation\tdamage\tstatus\test\tauction_start\tbid\tbuy_now\tsale_status\n"
            "0-46616776\tWA1EAAFY0R2054190\t2024\t261HP\t15,200 mi Actual\tArbella Insurance Company\tyes\tSalvage (MA)\tyes\tBoston (MA)\tFront end\tRun and Drive\t$12,000 - $18,000\t2026-12-30 14:30 GMT\t$500\t\tupcoming\n"
            "0-46473155\tWA1BAAFY6M2096293\t2021\t261HP\t25,000 mi Actual\tArbella Insurance Company\tyes\tSalvage (MA)\tyes\tBoston (MA)\tFront end\tRun and Drive\t$10,000 - $14,000\t2026-12-30 14:30 GMT\t$500\t\tupcoming\n"
            "1-70783406\tWA1GAAFY1R2000111\t2024\t261HP\t18,000 mi Actual\tGeico\tyes\tSalvage (OH)\tyes\tColumbus (OH)\tFront end\tRun and Drive\t$11,000 - $15,000\t2026-12-30 14:30 GMT\t$500\t\tupcoming\n"
            "1-94000001\tWA1CAAFY5R2004001\t2024\t261HP\t15,000 mi Actual\tGeico\tyes\tSalvage (OH)\tyes\tColumbus (OH)\tFront end\tRun and Drive\t$12,000 - $18,000\t2026-12-30 14:30 GMT\t$500\t\tupcoming\n"
            "1-94000002\tWA1CAAFY7R2004002\t2024\t261HP\t15,000 mi Actual\tGeico\tyes\tSalvage (OH)\tyes\tColumbus (OH)\tFront end\tRun and Drive\t$12,000 - $18,000\t2026-12-30 14:30 GMT\t$500\t\tupcoming\n",
            encoding="utf-8",
        )
        rc, plan = run_cli("plan", raw_backfill)
        self.assertEqual(rc, monitor.EXIT_OK)
        self.assertEqual([d["lot_id"] for d in plan["detail_urls"]], ["0-46473155", "0-46616776"])
        for d in plan["detail_urls"]:
            self.assertEqual(d["reasons"], ["secondary_damage_unchecked"])

        # --- Scenario 3: fail-closed when secondary_damage is empty or column omitted (existing, new, and combo) ---
        # 3a) Existing lot with empty secondary_damage cell
        det_exist_empty = self.tmp / "det_h2_exist_empty.tsv"
        det_exist_empty.write_text(
            "lot_id\tvin\tseller\tseller_approved\tsale_doc\tsecondary_damage\tvehicle_status\n"
            "0-46473155\tWA1BAAFY6M2096293\tArbella Insurance Company\tyes\tSalvage (MA)\tNone\tRun and Drive\n"
            "0-46616776\tWA1EAAFY0R2054190\tArbella Insurance Company\tyes\tSalvage (MA)\t\tRun and Drive\n",
            encoding="utf-8",
        )
        rc, out = run_cli("build", raw_backfill, det_path=det_exist_empty, write_side_effects=True)
        self.assertEqual(rc, monitor.EXIT_INCOMPLETE)
        self.assertEqual(out["status"], "incomplete")
        self.assertEqual(out["missing_detail_ids"], [])
        self.assertEqual(out["incomplete_secondary_detail_ids"], ["0-46616776"])
        self.assertEqual(sorted(p.name for p in snap_dir.glob("*.csv")), initial_snaps)
        self.assertFalse(excl_path.exists())

        # 3b) Missing secondary_damage column altogether in TSV
        det_no_sec_col = self.tmp / "det_h2_no_sec_col.tsv"
        det_no_sec_col.write_text(
            "lot_id\tvin\tseller\tseller_approved\n"
            "0-46473155\tWA1BAAFY6M2096293\tArbella Insurance Company\tyes\n"
            "0-46616776\tWA1EAAFY0R2054190\tArbella Insurance Company\tyes\n",
            encoding="utf-8",
        )
        rc, out = run_cli("build", raw_backfill, det_path=det_no_sec_col, write_side_effects=True)
        self.assertEqual(rc, monitor.EXIT_INCOMPLETE)
        self.assertEqual(out["status"], "incomplete")
        self.assertEqual(out["missing_detail_ids"], [])
        self.assertEqual(out["incomplete_secondary_detail_ids"], ["0-46473155", "0-46616776"])
        self.assertEqual(sorted(p.name for p in snap_dir.glob("*.csv")), initial_snaps)
        self.assertFalse(excl_path.exists())

        # 3c) New lot empty secondary_damage + simultaneous missing_detail_ids and incomplete_secondary_detail_ids
        raw_combo = self.tmp / "raw_h2_combo.tsv"
        raw_combo.write_text(
            "# all=3 observed_at=2026-12-28T07:05:00Z\n"
            "lot_id\tvin\tyear\thp\tmileage\tseller\tseller_approved\tsale_doc\texport_ok\tlocation\tdamage\tstatus\test\tauction_start\tbid\tbuy_now\tsale_status\n"
            "0-46616776\tWA1EAAFY0R2054190\t2024\t261HP\t15,200 mi Actual\tArbella Insurance Company\tyes\tSalvage (MA)\tyes\tBoston (MA)\tFront end\tRun and Drive\t$12,000 - $18,000\t2026-12-30 14:30 GMT\t$500\t\tupcoming\n"
            "1-94000010\tWA1CAAFY1R2004010\t2024\t261HP\t18,000 mi Actual\t---\t?\tSalvage (OH)\tyes\tColumbus (OH)\tFront end\tRun and Drive\t$12,000 - $17,000\t2026-12-30 14:30 GMT\t$500\t\tupcoming\n"
            "1-94000011\tWA1CAAFY3R2004011\t2024\t261HP\t19,000 mi Actual\tGeico\tyes\tSalvage (OH)\tyes\tColumbus (OH)\tRear\tRun and Drive\t$11,000 - $16,000\t2026-12-30 15:00 GMT\t$500\t\tupcoming\n",
            encoding="utf-8",
        )
        det_new_empty = self.tmp / "det_h2_new_empty.tsv"
        det_new_empty.write_text(
            "lot_id\tvin\tseller\tseller_approved\tsale_doc\tsecondary_damage\tvehicle_status\n"
            "0-46616776\tWA1EAAFY0R2054190\tArbella Insurance Company\tyes\tSalvage (MA)\tNone\tRun and Drive\n"
            "1-94000010\tWA1CAAFY1R2004010\tGeico\tyes\tSalvage (OH)\t\tRun and Drive\n"
            "1-94000011\tWA1CAAFY3R2004011\tGeico\tyes\tSalvage (OH)\tNone\tRun and Drive\n",
            encoding="utf-8",
        )
        rc, out = run_cli("build", raw_combo, det_path=det_new_empty, write_side_effects=True)
        self.assertEqual(rc, monitor.EXIT_INCOMPLETE)
        self.assertEqual(out["missing_detail_ids"], [])
        self.assertEqual(out["incomplete_secondary_detail_ids"], ["1-94000010"])
        self.assertEqual(sorted(p.name for p in snap_dir.glob("*.csv")), initial_snaps)
        self.assertFalse(excl_path.exists())

        det_both_missing_and_inc = self.tmp / "det_h2_combo.tsv"
        det_both_missing_and_inc.write_text(
            "lot_id\tvin\tseller\tseller_approved\tsale_doc\tsecondary_damage\tvehicle_status\n"
            "0-46616776\tWA1EAAFY0R2054190\tArbella Insurance Company\tyes\tSalvage (MA)\tNone\tRun and Drive\n"
            "1-94000010\tWA1CAAFY1R2004010\tGeico\tyes\tSalvage (OH)\t\tRun and Drive\n",
            encoding="utf-8",
        )
        rc, out = run_cli("build", raw_combo, det_path=det_both_missing_and_inc, write_side_effects=True)
        self.assertEqual(rc, monitor.EXIT_INCOMPLETE)
        self.assertEqual(out["status"], "incomplete")
        self.assertEqual(out["missing_detail_ids"], ["1-94000011"])
        self.assertEqual(out["incomplete_secondary_detail_ids"], ["1-94000010"])
        self.assertIn("1-94000011", out["reason"])
        self.assertIn("1-94000010", out["reason"])
        self.assertEqual(sorted(p.name for p in snap_dir.glob("*.csv")), initial_snaps)
        self.assertFalse(excl_path.exists())

        # --- Complete Scenario 1: backfill with None / --- + publish clears secondary_checked & open_questions ---
        det_backfill_ok = self.tmp / "det_h2_backfill_ok.tsv"
        det_backfill_ok.write_text(
            "lot_id\tvin\tseller\tseller_approved\tsale_doc\tsecondary_damage\tvehicle_status\n"
            "0-46616776\tWA1EAAFY0R2054190\tArbella Insurance Company\tyes\tSalvage (MA)\tNone\tRun and Drive\n"
            "0-46473155\tWA1BAAFY6M2096293\tArbella Insurance Company\tyes\tSalvage (MA)\t---\tRun and Drive\n",
            encoding="utf-8",
        )
        build_bf_path = self.tmp / "build_h2_backfill.json"
        rc, rep_bf = run_cli(
            "build", raw_backfill, det_path=det_backfill_ok, write_side_effects=True, out_path=build_bf_path,
        )
        self.assertEqual(rc, monitor.EXIT_OK)
        self.assertEqual(rep_bf["passed_count"], 5)

        self.assertEqual(
            monitor.main([
                "--repo-root", str(self.tmp), "publish",
                "--report", str(build_bf_path),
            ]),
            monitor.EXIT_OK,
        )
        lots_after_bf = reg.load_all_lots(self.tmp)
        for lid in ("0-46616776", "0-46473155"):
            lst = lots_after_bf[lid]["listing"]
            self.assertTrue(lst["secondary_checked"], lid)
            self.assertEqual(lst["secondary_damage"], "None", lid)
            self.assertFalse(
                any("Вторичное повреждение не проверено" in q for q in (lst.get("open_questions") or [])),
                f"{lid} still has secondary open_question: {lst.get('open_questions')}",
            )

        # Repeat plan MUST now return empty detail_urls!
        rc, plan_after_bf = run_cli("plan", raw_backfill)
        self.assertEqual(rc, monitor.EXIT_OK)
        self.assertEqual(plan_after_bf["detail_urls"], [])

        # --- Scenario 4a: no false positive on already-excluded dealer / Rollover with empty secondary_damage ---
        raw_excl_empty = self.tmp / "raw_h2_excl_empty.tsv"
        raw_excl_empty.write_text(
            "# all=2 observed_at=2026-12-28T07:10:00Z\n"
            "lot_id\tvin\tyear\thp\tmileage\tseller\tseller_approved\tsale_doc\texport_ok\tlocation\tdamage\tstatus\test\tauction_start\tbid\tbuy_now\tsale_status\n"
            "1-94000020\tWA1CAAFY5R2004020\t2024\t261HP\t18,000 mi Actual\t---\t?\tSalvage (OH)\tyes\tColumbus (OH)\tFront end\tRun and Drive\t$12,000 - $17,000\t2026-12-30 14:30 GMT\t$500\t\tupcoming\n"
            "1-94000021\tWA1CAAFY7R2004021\t2024\t261HP\t19,000 mi Actual\t---\t?\tSalvage (OH)\tyes\tColumbus (OH)\tFront end\tRun and Drive\t$12,000 - $17,000\t2026-12-30 14:30 GMT\t$500\t\tupcoming\n",
            encoding="utf-8",
        )
        det_excl_empty = self.tmp / "det_h2_excl_empty.tsv"
        det_excl_empty.write_text(
            "lot_id\tvin\tseller\tseller_approved\tsale_doc\tloss_type\tsecondary_damage\tvehicle_status\n"
            "1-94000020\tWA1CAAFY5R2004020\tMetro Auto Sales\tno\tSalvage (OH)\t\t\tRun and Drive\n"
            "1-94000021\tWA1CAAFY7R2004021\tGeico\tyes\tSalvage (OH)\tRollover\t\tRun and Drive\n",
            encoding="utf-8",
        )
        build_excl_path = self.tmp / "build_h2_excl_empty.json"
        rc, out_excl = run_cli("build", raw_excl_empty, det_path=det_excl_empty, write_side_effects=True, out_path=build_excl_path)
        self.assertEqual(rc, monitor.EXIT_OK)
        self.assertEqual(out_excl["passed_count"], 0)
        self.assertEqual(out_excl["excluded_by_reason"].get("damage_loss:rollover"), 1)
        self.assertTrue(
            any(k.startswith("seller_non_insurer") or k == "seller_not_approved" for k in out_excl["excluded_by_reason"]),
            out_excl["excluded_by_reason"],
        )
        self.assertFalse(excl_path.exists())
        self.assertIn("1-94000020", out_excl["excluded_cache_delta"])
        self.assertIn("1-94000021", out_excl["excluded_cache_delta"])
        self.assertEqual(
            monitor.main(["--repo-root", str(self.tmp), "publish", "--report", str(build_excl_path)]),
            monitor.EXIT_OK,
        )
        excl_data = json.loads(excl_path.read_text(encoding="utf-8"))["lots"]
        self.assertIn("1-94000020", excl_data)
        self.assertIn("1-94000021", excl_data)

        # --- Scenario 4b: existing lot with secondary_checked=True + seller_status=unverified + seller-only TSV (no secondary_damage col) ---
        raw_seller_only = self.tmp / "raw_h2_seller_only.tsv"
        raw_seller_only.write_text(
            "# all=1 observed_at=2026-12-28T07:15:00Z\n"
            "lot_id\tvin\tyear\thp\tmileage\tseller\tseller_approved\tsale_doc\texport_ok\tlocation\tdamage\tstatus\test\tauction_start\tbid\tbuy_now\tsale_status\n"
            "1-94000003\tWA1CAAFY9R2004003\t2024\t261HP\t15,000 mi Actual\t---\t?\tSalvage (MA)\tyes\tBoston (MA)\tFront end\tRun and Drive\t$12,000 - $18,000\t2026-12-30 14:30 GMT\t$500\t\tupcoming\n",
            encoding="utf-8",
        )
        rc, plan_so = run_cli("plan", raw_seller_only)
        self.assertEqual(rc, monitor.EXIT_OK)
        self.assertEqual(len(plan_so["detail_urls"]), 1)
        self.assertEqual(plan_so["detail_urls"][0]["lot_id"], "1-94000003")
        self.assertEqual(plan_so["detail_urls"][0]["reasons"], ["seller_missing_or_unverified"])

        det_seller_only = self.tmp / "det_h2_seller_only.tsv"
        det_seller_only.write_text(
            "lot_id\tseller\tseller_approved\n"
            "1-94000003\tGeico\tyes\n",
            encoding="utf-8",
        )
        rc, out_so = run_cli("build", raw_seller_only, det_path=det_seller_only)
        self.assertEqual(rc, monitor.EXIT_OK)
        self.assertEqual(out_so["passed_count"], 1)
        self.assertEqual(out_so["passing"][0]["seller_status"], "insurer")

        # Seller still remaining unverified after status=ok MUST fail-closed (`incomplete_seller_detail_ids`, exit 2)
        det_seller_still_unv = self.tmp / "det_h2_seller_still_unv.tsv"
        det_seller_still_unv.write_text(
            "lot_id\tseller\tseller_approved\n"
            "1-94000003\tNo information\t?\n",
            encoding="utf-8",
        )
        rc, out_so_unv = run_cli("build", raw_seller_only, det_path=det_seller_still_unv)
        self.assertEqual(rc, monitor.EXIT_INCOMPLETE)
        self.assertEqual(out_so_unv["incomplete_seller_detail_ids"], ["1-94000003"])

        # With --allow-incomplete-details opt-in, build proceeds and records unverified seller
        buf_opt = io.StringIO()
        with contextlib.redirect_stdout(buf_opt):
            rc_opt = monitor.main([
                "--repo-root", str(self.tmp), "build",
                "--search", "audi-q5-2021-2024", "--raw", str(raw_seller_only),
                "--details", str(det_seller_still_unv), "--allow-incomplete-details", "--vpic-mode", "off",
            ])
        self.assertEqual(rc_opt, monitor.EXIT_OK)
        self.assertEqual(json.loads(buf_opt.getvalue())["passing"][0]["seller_status"], "unverified")

        # --- Scenario 5: anti-loop (load_registry_index monotonic merge over stale registry/lots/ cards) ---
        raw_antiloop = self.tmp / "raw_h2_antiloop.tsv"
        raw_antiloop.write_text(
            "# all=2 observed_at=2026-12-28T07:20:00Z\n"
            "lot_id\tvin\tyear\thp\tmileage\tseller\tseller_approved\tsale_doc\texport_ok\tlocation\tdamage\tstatus\test\tauction_start\tbid\tbuy_now\tsale_status\n"
            "1-94000004\tWA1CAAFY0R2004004\t2024\t261HP\t15,000 mi Actual\tArbella Insurance Company\tyes\tSalvage (MA)\tyes\tBoston (MA)\tFront end\tRun and Drive\t$12,000 - $18,000\t2026-12-30 14:30 GMT\t$500\t\tupcoming\n"
            "1-94000005\tWA1CAAFY2R2004005\t2024\t261HP\t15,000 mi Actual\t---\t?\tSalvage (MA)\tyes\tBoston (MA)\tFront end\tRun and Drive\t$12,000 - $18,000\t2026-12-30 14:30 GMT\t$500\t\tupcoming\n",
            encoding="utf-8",
        )
        rc, plan_al1 = run_cli("plan", raw_antiloop)
        self.assertEqual(rc, monitor.EXIT_OK)
        self.assertEqual([d["lot_id"] for d in plan_al1["detail_urls"]], ["1-94000004", "1-94000005"])

        det_antiloop = self.tmp / "det_h2_antiloop.tsv"
        det_antiloop.write_text(
            "lot_id\tvin\tseller\tseller_approved\tsale_doc\tsecondary_damage\tvehicle_status\n"
            "1-94000004\tWA1CAAFY0R2004004\tArbella Insurance Company\tyes\tSalvage (MA)\tWater/Flood\tRun and Drive\n"
            "1-94000005\tWA1CAAFY2R2004005\tBad Dealer Motors\tno\tSalvage (MA)\t\tRun and Drive\n",
            encoding="utf-8",
        )
        build_al_path = self.tmp / "build_h2_antiloop.json"
        rc, out_al = run_cli("build", raw_antiloop, det_path=det_antiloop, write_side_effects=True, out_path=build_al_path)
        self.assertEqual(rc, monitor.EXIT_OK)
        self.assertEqual(out_al["passed_count"], 0)
        self.assertEqual(out_al["excluded_by_reason"].get("damage_secondary:water"), 1)
        self.assertTrue(
            any(k.startswith("seller_non_insurer") or k == "seller_not_approved" for k in out_al["excluded_by_reason"]),
            out_al["excluded_by_reason"],
        )
        self.assertEqual(
            monitor.main(["--repo-root", str(self.tmp), "publish", "--report", str(build_al_path)]),
            monitor.EXIT_OK,
        )

        # Verify existing registry/lots/ cards WERE synced with confirmed Step-3 exclusion facts (`M-P0-1`),
        # preserving decision/auction_state so BOARD hides them in `hidden_out_of_criteria`!
        lots_synced = reg.load_all_lots(self.tmp)
        self.assertTrue(lots_synced["1-94000004"]["listing"]["secondary_checked"])
        self.assertEqual(lots_synced["1-94000004"]["listing"]["secondary_damage"], "Water/Flood")
        self.assertEqual(lots_synced["1-94000004"]["decision"], "watching")
        self.assertEqual(lots_synced["1-94000005"]["listing"]["seller_status"], "non_insurer")
        self.assertEqual(lots_synced["1-94000005"]["decision"], "new")
        # Fix fixture legacy snapshot sort so monitor audit verifies clean state
        prev_csv_h2 = self.tmp / "snapshots" / "audi-q5-2021-2024" / "2026-12-22T0706Z.csv"
        lines_h2 = prev_csv_h2.read_text(encoding="utf-8").splitlines()
        prev_csv_h2.write_text("\n".join([lines_h2[0]] + sorted(lines_h2[1:])) + "\n", encoding="utf-8", newline="\n")
        self.assertEqual(
            monitor.main(["--repo-root", str(self.tmp), "audit", "--offline"]),
            monitor.EXIT_OK,
        )

        # Repeat plan MUST immediately exclude both via merged excluded_lots.json facts and NOT loop them into detail_urls!
        rc, plan_al2 = run_cli("plan", raw_antiloop)
        self.assertEqual(rc, monitor.EXIT_OK)
        self.assertEqual(plan_al2["excluded_by_reason"].get("damage_secondary:water"), 1)
        self.assertTrue(
            any(k.startswith("seller_non_insurer") or k == "seller_not_approved" for k in plan_al2["excluded_by_reason"]),
            plan_al2["excluded_by_reason"],
        )
        self.assertEqual(plan_al2["detail_urls"], [])

        # --- Scenario 6: registry.py audit == 0 on temp repo after publish ---
        self.assertEqual(reg.main(["--repo-root", str(self.tmp), "audit"]), 0)

    def test_detail_not_found_excludes_new_lot_transitions_existing_and_skips_vpic_and_cache(self) -> None:
        import contextlib
        import io
        from unittest import mock

        def seed_lot(
            *,
            lot_id: str,
            vin: str,
            year: int = 2024,
            trim: str = "Prestige",
            decision: str = "new",
            auction_state: str = "upcoming",
            secondary_checked: bool = False,
            current_bid_usd: int = 1500,
            auction_start_gmt: str = "2026-12-30 14:30",
        ) -> None:
            v = {
                "schema_version": 3,
                "entity": "vehicle",
                "vin": vin,
                "line": "audi-q5-2021-2024",
                "vehicle": {
                    "make": "Audi",
                    "model": "Q5",
                    "year": year,
                    "manufacture_year": None,
                    "manufacture_date_raw": None,
                    "trim": trim,
                    "engine": "45 TFSI",
                    "body": "SUV",
                    "drive": "AWD",
                    "confirmed_packages": [],
                    "window_sticker_source": None,
                    "first_seen_at": "2026-12-22T07:06:00Z",
                },
                "provenance": {},
                "external_history_rounds": [],
            }
            l = {
                "schema_version": 3,
                "entity": "lot",
                "lot_id": lot_id,
                "vin": vin,
                "line": "audi-q5-2021-2024",
                "platform": "IAAI" if lot_id.startswith("0-") else "Copart",
                "url": f"https://bid.cars/en/lot/{lot_id}",
                "first_seen_at": "2026-12-22T07:06:00Z",
                "last_seen_at": "2026-12-22T07:06:00Z",
                "first_snapshot": "snapshots/audi-q5-2021-2024/2026-12-22T0706Z.csv",
                "auction_state": auction_state,
                "decision": decision,
                "decision_reason": None,
                "decision_at": None,
                "v_limit_usd": None,
                "counteroffer_usd": None,
                "listing": {
                    "mileage_k": 18,
                    "mileage_conf": 100,
                    "odometer_status": "Actual",
                    "seller": "Arbella Insurance Company",
                    "seller_approved": True,
                    "seller_status": "insurer",
                    "sale_doc": "Salvage (MA)",
                    "export_ok": True,
                    "location": "Boston (MA)",
                    "damage": "Front end",
                    "secondary_damage": "None" if secondary_checked else None,
                    "secondary_checked": secondary_checked,
                    "vehicle_status": "Run and Drive",
                    "airbags": "Intact",
                    "keys": "Present",
                    "est_min_usd": 12000,
                    "est_max_usd": 18000,
                    "auction_start_gmt": auction_start_gmt,
                    "current_bid_usd": current_bid_usd,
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

        # --- 1) Direct evaluate_lots invariant check: 404 lot skipped in Pass 1 BEFORE decode_vin / NHTSA vPIC ---
        common_rules, search_cfg, model_rules = monitor.load_configs(self.tmp, "audi-q5-2021-2024")
        reg_idx = monitor.load_registry_index(self.tmp)
        raw_direct = {
            "observed_at": "2026-12-28T08:00:00Z",
            "lots": [{
                "lot_id": "1-95000001",
                "vin": "WA1ZZAFY5R2005001",  # unknown VIN code ZZ -> would trigger vPIC fallback if not skipped
                "year": 2024,
                "horsepower": 201,
                "odometer_mi": 15000,
                "seller": "---",
                "seller_approved": None,
                "sale_doc": "Salvage (OH)",
                "export_ok": True,
                "damage": "Front end",
                "status": "Run and Drive",
            }],
        }
        vpic_called = False

        def _forbid_vpic(_batch: list[tuple[str, int | None]]) -> list[dict]:
            nonlocal vpic_called
            vpic_called = True
            raise AssertionError("NHTSA vPIC fetcher must not be called for 404 lots")

        ev_direct = monitor.evaluate_lots(
            raw_direct,
            common_rules,
            search_cfg,
            model_rules,
            reg_idx,
            details_not_found_ids={"1-95000001"},
            vpic_mode="auto",
            vpic_cache_path=self.tmp / "state" / "vpic_cache.json",
            vpic_fetcher=_forbid_vpic,
        )
        self.assertFalse(vpic_called)
        self.assertEqual(ev_direct["total_raw"], 1)
        self.assertEqual(ev_direct["passed_count"], 0)
        self.assertEqual(ev_direct["passing"], [])
        self.assertEqual(ev_direct["detail_urls"], [])
        self.assertEqual(ev_direct["excluded_by_reason"], {"detail_not_found": 1})
        self.assertEqual(ev_direct["raw_lot_ids"], ["1-95000001"])
        self.assertEqual(ev_direct["unverified_sellers"], [])
        self.assertEqual(ev_direct["relisted_lots"], [])
        self.assertEqual(ev_direct["unknown_vin_codes"], [])
        self.assertEqual(ev_direct["vin_power_mismatches"], [])
        self.assertEqual(ev_direct["vpic_fetched_count"], 0)

        # --- 2-5) Full E2E build (--write-snapshot --update-cache) + publish (--no-git --thumbs-mode off) ---
        # Prepare registry state:
        #   - 0-46473155 (in prev snapshot, decision=new, upcoming, secondary_checked=False) -> 404 -> MUST become disappeared!
        #   - 0-46616776 (in prev snapshot, decision=watching, pending_result, secondary_checked=False) -> 404 -> MUST stay pending_result!
        #   - 1-95000002 (NOT in prev snapshot, existing decision=new, upcoming, secondary_checked=False) -> 404 -> MUST become disappeared!
        #   - 1-95000003 (NOT in prev snapshot, existing decision=watching, sold) -> 404 -> MUST stay sold!
        #   - 1-95000004 (in prev snapshot, existing decision=new, upcoming, unverified) -> dealer in details -> excluded & cached (NOT 404), sorts after 404!
        #   - 1-95000001 (brand-new lot, unknown VIN WA1ZZAFY5R2005001) -> 404 -> NO lot/vehicle card created, NO vPIC, NO excluded cache!
        self.assertEqual(
            reg.main(["--repo-root", str(self.tmp), "decide", "--lot", "0-46616776", "--decision", "watching", "--auction-state", "pending_result"]),
            0,
        )
        vehs_cur = reg.load_all_vehicles(self.tmp)
        lots_cur = reg.load_all_lots(self.tmp)
        for lid in ("0-46473155", "0-46616776"):
            lobj = lots_cur[lid]
            lobj["listing"]["secondary_checked"] = False
            lobj["listing"]["secondary_damage"] = None
            reg.save_lot_card(self.tmp, lobj, vehs_cur[lobj["vin"]], sibling_lots=[lobj])

        seed_lot(
            lot_id="1-95000002", vin="WA1CAAFY7R2005002", trim="Prestige",
            decision="new", auction_state="upcoming", secondary_checked=False,
            current_bid_usd=1500, auction_start_gmt="2026-12-30 14:30",
        )
        seed_lot(
            lot_id="1-95000003", vin="WA1CAAFY9R2005003", trim="Prestige",
            decision="watching", auction_state="sold", secondary_checked=True,
            current_bid_usd=9200, auction_start_gmt="2026-12-25 14:30",
        )
        seed_lot(
            lot_id="1-95000004", vin="WA1CAAFY0R2005004", trim="Prestige",
            decision="new", auction_state="upcoming", secondary_checked=False,
            current_bid_usd=700, auction_start_gmt="2026-12-30 16:00",
        )
        prev_csv = self.tmp / "snapshots" / "audi-q5-2021-2024" / "2026-12-22T0706Z.csv"
        prev_csv.write_text(
            prev_csv.read_text(encoding="utf-8")
            + "1-95000004,Copart,2024,Prestige 45 TFSI,WA1CAAFY0R2005004,18,100,---,unverified,Salvage (MA),yes,Boston (MA),Front end,Run and Drive,12000,18000,2026-12-30 16:00,700,,https://bid.cars/en/lot/1-95000004\n",
            encoding="utf-8",
            newline="\n",
        )

        raw_404_tsv = self.tmp / "raw_h3_404.tsv"
        raw_404_tsv.write_text(
            "# all=6 observed_at=2026-12-28T08:15:00Z\n"
            "lot_id\tvin\tyear\thp\tmileage\tseller\tseller_approved\tsale_doc\texport_ok\tlocation\tdamage\tstatus\test\tauction_start\tbid\tbuy_now\tsale_status\n"
            "0-46473155\tWA1BAAFY6M2096293\t2021\t261HP\t35,000 mi Actual\tState Farm Group Insurance\tyes\tSalvage (MO)\tyes\tSt. Louis (IL)\tRight front\tRun and Drive\t$10,350 - $14,160\t2026-12-30 14:30 GMT\t$3,650\t\tupcoming\n"
            "0-46616776\tWA1EAAFY0R2054190\t2024\t261HP\t15,200 mi Actual\tArbella Insurance Company\tyes\tSalvage (MA)\tyes\tBoston (MA)\tLeft front\tRun and Drive\t$12,740 - $19,430\t2026-12-30 14:30 GMT\t$0\t\tupcoming\n"
            "1-95000001\tWA1ZZAFY5R2005001\t2024\t261HP\t15,000 mi Actual\t---\t?\tSalvage (OH)\tyes\tColumbus (OH)\tFront end\tRun and Drive\t$12,000 - $17,000\t2026-12-30 14:30 GMT\t$500\t\tupcoming\n"
            "1-95000002\tWA1CAAFY7R2005002\t2024\t261HP\t18,000 mi Actual\tArbella Insurance Company\tyes\tSalvage (MA)\tyes\tBoston (MA)\tFront end\tRun and Drive\t$12,000 - $18,000\t2026-12-30 14:30 GMT\t$1,500\t\tupcoming\n"
            "1-95000003\tWA1CAAFY9R2005003\t2024\t261HP\t18,000 mi Actual\tArbella Insurance Company\tyes\tSalvage (MA)\tyes\tBoston (MA)\tFront end\tRun and Drive\t$12,000 - $18,000\t2026-12-30 14:30 GMT\t$9,200\t\tupcoming\n"
            "1-95000004\tWA1CAAFY0R2005004\t2024\t261HP\t18,000 mi Actual\t---\t?\tSalvage (MA)\tyes\tBoston (MA)\tFront end\tRun and Drive\t$12,000 - $18,000\t2026-12-30 16:00 GMT\t$700\t\tupcoming\n",
            encoding="utf-8",
        )
        det_404_tsv = self.tmp / "det_h3_404.tsv"
        det_404_tsv.write_text(
            "lot_id\tvin\tseller\tseller_approved\tsale_doc\tsecondary_damage\trow_status\tvehicle_status\n"
            "0-46473155\tWA1BAAFY6M2096293\t\t\t\t\tnot_found\t\n"
            "0-46616776\tWA1EAAFY0R2054190\t\t\t\t\tnot_found\t\n"
            "1-95000001\tWA1ZZAFY5R2005001\t\t\t\t\tnot_found\t\n"
            "1-95000002\tWA1CAAFY7R2005002\t\t\t\t\tnot_found\t\n"
            "1-95000003\tWA1CAAFY9R2005003\t\t\t\t\tnot_found\t\n"
            "1-95000004\tWA1CAAFY0R2005004\tMetro Auto Sales\tno\tSalvage (MA)\tNone\tok\tRun and Drive\n",
            encoding="utf-8",
        )

        build_out_path = self.tmp / "build_h3_404.json"
        buf_build = io.StringIO()
        with (
            mock.patch.object(monitor.vin_validator, "fetch_vpic_batch", side_effect=AssertionError("vPIC must not run for 404 lots")),
            contextlib.redirect_stdout(buf_build),
        ):
            rc_build = monitor.main([
                "--repo-root", str(self.tmp), "build",
                "--search", "audi-q5-2021-2024",
                "--raw", str(raw_404_tsv),
                "--details", str(det_404_tsv),
                "--vpic-mode", "auto",
                "--write-snapshot",
                "--update-cache",
                "--out", str(build_out_path),
            ])
        self.assertEqual(rc_build, monitor.EXIT_OK)
        rep = json.loads(build_out_path.read_text(encoding="utf-8"))
        self.assertEqual(rep["passed_count"], 0)
        self.assertEqual(rep["passing"], [])
        self.assertEqual(rep["excluded_by_reason"].get("detail_not_found"), 5)
        self.assertEqual(
            rep["details_not_found"],
            ["0-46473155", "0-46616776", "1-95000001", "1-95000002", "1-95000003"],
        )
        self.assertEqual(rep["vpic_fetched_count"], 0)
        self.assertEqual(rep["unverified_sellers"], [])
        self.assertEqual(rep["unknown_vin_codes"], [])
        self.assertEqual(
            sorted(d["lot_id"] for d in rep["diff"]["disappeared_lots"]),
            ["0-46473155", "0-46616776", "1-95000004"],
        )

        # Build is read-only: excluded_cache_delta carries ONLY the verified dealer lot, NEVER any 404 lot
        excl_path = self.tmp / "state" / "excluded_lots.json"
        self.assertFalse(excl_path.exists())
        self.assertIn("1-95000004", rep["excluded_cache_delta"])
        for nf_lid in ("0-46473155", "0-46616776", "1-95000001", "1-95000002", "1-95000003"):
            self.assertNotIn(nf_lid, rep["excluded_cache_delta"])

        # Publish and verify registry, persisted excluded cache, + read-only not_seen_in_listing (ZERO 404 card mutations!)
        buf_pub = io.StringIO()
        with contextlib.redirect_stdout(buf_pub):
            rc_pub = monitor.main([
                "--repo-root", str(self.tmp), "publish",
                "--report", str(build_out_path),
            ])
        self.assertEqual(rc_pub, monitor.EXIT_OK)
        pub_out = json.loads(buf_pub.getvalue())
        self.assertTrue(excl_path.exists())
        excl_lots = json.loads(excl_path.read_text(encoding="utf-8"))["lots"]
        self.assertIn("1-95000004", excl_lots)
        for nf_lid in ("0-46473155", "0-46616776", "1-95000001", "1-95000002", "1-95000003"):
            self.assertNotIn(nf_lid, excl_lots)

        # New 404 lot (1-95000001 / WA1ZZAFY5R2005001) MUST NOT create lot or vehicle cards
        self.assertEqual(pub_out["lots_created"], [])
        self.assertEqual(pub_out["vehicles_created"], [])
        self.assertFalse((self.tmp / "registry" / "lots" / "audi-q5-2021-2024" / "1-95000001.md").exists())
        self.assertFalse((self.tmp / "registry" / "vehicles" / "audi-q5-2021-2024" / "WA1ZZAFY5R2005001.md").exists())

        # Existing 404 lots MUST NOT be mutated by MONITOR (lifecycle belongs to HISTORY)
        self.assertNotIn("lots_marked_disappeared", pub_out)
        self.assertNotIn("disappeared_summary", pub_out)
        lots_after = reg.load_all_lots(self.tmp)
        self.assertNotIn("1-95000001", lots_after)
        self.assertEqual(lots_after["0-46473155"]["auction_state"], "upcoming")
        self.assertEqual(lots_after["1-95000002"]["auction_state"], "upcoming")
        self.assertEqual(lots_after["0-46616776"]["auction_state"], "pending_result")
        self.assertEqual(lots_after["1-95000003"]["auction_state"], "sold")
        self.assertEqual(lots_after["1-95000004"]["auction_state"], "upcoming")
        for untouched_lid in ("0-46473155", "1-95000002", "0-46616776", "1-95000003"):
            self.assertNotIn(f"registry/lots/audi-q5-2021-2024/{untouched_lid}.md", pub_out["modified_files"])
        # 1-95000004 was NOT 404 — Step 3 confirmed non_insurer, so its listing was synced (decision/state untouched!)
        self.assertIn("1-95000004", pub_out["lots_excluded_synced"])
        self.assertEqual(lots_after["1-95000004"]["listing"]["seller_status"], "non_insurer")
        self.assertEqual(lots_after["1-95000004"]["decision"], "new")
        self.assertEqual(lots_after["1-95000004"]["auction_state"], "upcoming")

        # Verify read-only not_seen_in_listing contents and sort order:
        #   watching+404 (0-46616776, 1-95000003) -> new+404 (0-46473155, 1-95000002) -> new+filtered (1-95000004)
        ns = pub_out["not_seen_in_listing"]
        self.assertEqual(
            [x["lot_id"] for x in ns],
            ["0-46616776", "1-95000003", "0-46473155", "1-95000002", "1-95000004"],
        )
        ns_by_id = {x["lot_id"]: x for x in ns}
        self.assertNotIn("1-95000001", ns_by_id)
        for entry in ns:
            self.assertNotIn("old_auction_state", entry)
            self.assertNotIn("new_auction_state", entry)

        self.assertFalse(ns_by_id["0-46473155"]["absent_from_raw"])
        self.assertTrue(ns_by_id["0-46473155"]["detail_not_found"])
        self.assertEqual(ns_by_id["0-46473155"]["auction_state"], "upcoming")

        self.assertFalse(ns_by_id["0-46616776"]["absent_from_raw"])
        self.assertTrue(ns_by_id["0-46616776"]["detail_not_found"])
        self.assertEqual(ns_by_id["0-46616776"]["auction_state"], "pending_result")

        self.assertFalse(ns_by_id["1-95000002"]["absent_from_raw"])
        self.assertTrue(ns_by_id["1-95000002"]["detail_not_found"])
        self.assertEqual(ns_by_id["1-95000002"]["trim"], "Prestige 45 TFSI")
        self.assertEqual(ns_by_id["1-95000002"]["auction_state"], "upcoming")
        self.assertEqual(ns_by_id["1-95000002"]["last_auction_start_gmt"], "2026-12-30 14:30")
        self.assertEqual(ns_by_id["1-95000002"]["last_bid_usd"], "1500")

        self.assertFalse(ns_by_id["1-95000003"]["absent_from_raw"])
        self.assertTrue(ns_by_id["1-95000003"]["detail_not_found"])
        self.assertEqual(ns_by_id["1-95000003"]["auction_state"], "sold")

        self.assertFalse(ns_by_id["1-95000004"]["absent_from_raw"])
        self.assertFalse(ns_by_id["1-95000004"]["detail_not_found"])
        self.assertEqual(ns_by_id["1-95000004"]["auction_state"], "upcoming")

        # Audit temp repo after publish -> exit code 0
        self.assertEqual(reg.main(["--repo-root", str(self.tmp), "audit"]), 0)

    def test_plan_and_build_full_state_sale_doc_seller_filtering_and_flags(self) -> None:
        raw_tsv = self.tmp / "raw_h4_sale_doc.tsv"
        raw_tsv.write_text(
            "# all=3 observed_at=2026-12-28T10:00:00Z\n"
            "lot_id\tvin\tyear\thp\tmileage\tseller\tseller_approved\tsale_doc\texport_ok\tlocation\tdamage\tstatus\test\tauction_start\tbid\tbuy_now\tsale_status\n"
            "1-96000001\tWA1EAAFY1R2006001\t2024\t261HP\t15,000 mi Actual\tNo information\tyes\tCT (Arizona)\tyes\tPhoenix (AZ)\tFront end\tRun and Drive\t$12,000 - $17,000\t2026-12-30 15:00 GMT\t$500\t\tupcoming\n"
            "1-96000002\tWA1EAAFY3R2006002\t2024\t261HP\t18,000 mi Actual\tInsurance Company\tyes\tCT (Arizona)\tyes\tPhoenix (AZ)\tFront end\tRun and Drive\t$12,000 - $17,000\t2026-12-30 15:00 GMT\t$500\t\tupcoming\n"
            "1-96000003\tWA1EAAFY5R2006003\t2024\t261HP\t20,000 mi Actual\tGeico\tyes\tSC (California)\tyes\tLos Angeles (CA)\tRear\tRun and Drive\t$12,000 - $17,000\t2026-12-30 15:00 GMT\t$500\t\tupcoming\n",
            encoding="utf-8",
        )

        plan_out = self.tmp / "plan_h4.json"
        self.assertEqual(
            monitor.main([
                "--repo-root", str(self.tmp), "plan",
                "--search", "audi-q5-2021-2024",
                "--raw", str(raw_tsv),
                "--out", str(plan_out),
            ]),
            monitor.EXIT_OK,
        )
        plan = json.loads(plan_out.read_text(encoding="utf-8"))
        self.assertEqual(plan["excluded_by_reason"].get("seller_no_info_clean_title"), 1)
        self.assertEqual([d["lot_id"] for d in plan["detail_urls"]], ["1-96000002", "1-96000003"])

        det_tsv = self.tmp / "det_h4_sale_doc.tsv"
        det_tsv.write_text(
            "lot_id\tvin\tseller\tseller_approved\tsale_doc\texport_ok\tprimary_damage\tsecondary_damage\tvehicle_status\tairbags\tkeys\n"
            "1-96000002\tWA1EAAFY3R2006002\tInsurance Company\tyes\tCT (Arizona)\tyes\tFront end\tNone\tRun and Drive\tIntact\tPresent\n"
            "1-96000003\tWA1EAAFY5R2006003\tGeico\tyes\tSC (California)\tyes\tRear\tNone\tRun and Drive\tIntact\tPresent\n",
            encoding="utf-8",
        )
        build_out = self.tmp / "build_h4.json"
        self.assertEqual(
            monitor.main([
                "--repo-root", str(self.tmp), "build",
                "--search", "audi-q5-2021-2024",
                "--raw", str(raw_tsv),
                "--details", str(det_tsv),
                "--out", str(build_out),
            ]),
            monitor.EXIT_OK,
        )
        rep = json.loads(build_out.read_text(encoding="utf-8"))
        self.assertEqual(rep["excluded_by_reason"].get("seller_no_info_clean_title"), 1)
        self.assertEqual(rep["passed_count"], 2)
        by_id = {lot["lot_id"]: lot for lot in rep["passing"]}
        self.assertNotIn("1-96000001", by_id)
        self.assertEqual(by_id["1-96000002"]["_meta"]["doc_class"], "clean")
        self.assertIn("check_doc", by_id["1-96000002"]["_meta"]["flags"])
        self.assertNotIn("doc_unverified", by_id["1-96000002"]["_meta"]["flags"])
        self.assertEqual(by_id["1-96000003"]["_meta"]["doc_class"], "salvage")
        self.assertEqual(by_id["1-96000003"]["_meta"]["flags"], [])

    def test_c1_build_fail_closed_without_details_and_allow_incomplete_opt_in(self) -> None:
        import contextlib
        import io
        from unittest import mock

        snap_dir = self.tmp / "snapshots" / "audi-q5-2021-2024"
        initial_snaps = sorted(p.name for p in snap_dir.glob("*.csv"))
        excl_path = self.tmp / "state" / "excluded_lots.json"
        vpic_cache_path = self.tmp / "state" / "vpic_cache.json"
        self.assertFalse(excl_path.exists())
        self.assertFalse(vpic_cache_path.exists())

        # Raw TSV has a new lot with unknown VIN code `ZZ` (would trigger vPIC write) and missing secondary_damage
        raw_tsv = self.tmp / "raw_c1.tsv"
        raw_tsv.write_text(
            "# all=1 observed_at=2026-12-28T11:00:00Z\n"
            "lot_id\tvin\tyear\thp\tmileage\tseller\tseller_approved\tsale_doc\texport_ok\tlocation\tdamage\tstatus\test\tauction_start\tbid\tbuy_now\tsale_status\n"
            "1-97000001\tWA1ZZAFY5R2007001\t2024\t261HP\t18,000 mi Actual\t---\t?\tSalvage (OH)\tyes\tColumbus (OH)\tFront end\tRun and Drive\t$12,000 - $17,000\t2026-12-30 14:30 GMT\t$500\t\tupcoming\n",
            encoding="utf-8",
        )

        fake_vpic_row = {
            "ErrorCode": "0",
            "Make": "AUDI",
            "Model": "Q5",
            "ModelYear": "2024",
            "Series": "SUV",
            "Series2": "",
            "Trim": "quattro Prestige",
            "Trim2": "",
            "BodyClass": "Sport Utility Vehicle (SUV)/Multi-Purpose Vehicle (MPV)",
            "DriveType": "AWD/All-Wheel Drive",
            "EngineHP": "261",
            "FuelTypePrimary": "Gasoline",
            "FuelTypeSecondary": "",
            "ElectrificationLevel": "",
        }

        # 1) Without --details and without --allow-incomplete-details -> EXIT_INCOMPLETE (2), ZERO disk mutations!
        buf_fail = io.StringIO()
        with (
            mock.patch.object(monitor.vin_validator, "fetch_vpic_batch", return_value=[fake_vpic_row]),
            contextlib.redirect_stdout(buf_fail),
        ):
            rc_fail = monitor.main([
                "--repo-root", str(self.tmp), "build",
                "--search", "audi-q5-2021-2024",
                "--raw", str(raw_tsv),
                "--vpic-mode", "auto",
                "--write-snapshot",
                "--update-cache",
            ])
        self.assertEqual(rc_fail, monitor.EXIT_INCOMPLETE)
        out_fail = json.loads(buf_fail.getvalue())
        self.assertEqual(out_fail["status"], "incomplete")
        self.assertEqual(out_fail["missing_detail_ids"], ["1-97000001"])
        self.assertEqual(out_fail["incomplete_secondary_detail_ids"], [])
        self.assertEqual(sorted(p.name for p in snap_dir.glob("*.csv")), initial_snaps)
        self.assertFalse(excl_path.exists())
        self.assertFalse(vpic_cache_path.exists())

        # 2) Same call with explicit --allow-incomplete-details -> EXIT_OK (0), read-only build emits deltas, publish writes snapshot & vPIC cache!
        build_ok_path = self.tmp / "build_c1_ok.json"
        buf_ok = io.StringIO()
        with (
            mock.patch.object(monitor.vin_validator, "fetch_vpic_batch", return_value=[fake_vpic_row]),
            contextlib.redirect_stdout(buf_ok),
        ):
            rc_ok = monitor.main([
                "--repo-root", str(self.tmp), "build",
                "--search", "audi-q5-2021-2024",
                "--raw", str(raw_tsv),
                "--vpic-mode", "auto",
                "--allow-incomplete-details",
                "--write-snapshot",
                "--update-cache",
                "--out", str(build_ok_path),
            ])
        self.assertEqual(rc_ok, monitor.EXIT_OK)
        out_ok = json.loads(buf_ok.getvalue())
        self.assertEqual(out_ok["passed_count"], 1)
        self.assertFalse(out_ok["snapshot_written"])
        self.assertTrue(out_ok["write_snapshot"])
        self.assertIn("WA1ZZAFY:2024", out_ok["vpic_cache_delta"])
        self.assertEqual(sorted(p.name for p in snap_dir.glob("*.csv")), initial_snaps)
        self.assertFalse(vpic_cache_path.exists())

        buf_pub = io.StringIO()
        with contextlib.redirect_stdout(buf_pub):
            rc_pub = monitor.main([
                "--repo-root", str(self.tmp), "publish",
                "--report", str(build_ok_path),
            ])
        self.assertEqual(rc_pub, monitor.EXIT_OK)
        pub_ok = json.loads(buf_pub.getvalue())
        self.assertTrue(pub_ok["snapshot_written"])
        self.assertTrue(pub_ok["vpic_cache_updated"])
        self.assertTrue(vpic_cache_path.exists())

    def test_c2_empty_detail_cells_preserve_seller_sale_doc_and_override_location(self) -> None:
        # Pre-seed excluded_lots.json with an already-verified dealer seller on 1-97100002
        excl_path = self.tmp / "state" / "excluded_lots.json"
        excl_path.parent.mkdir(parents=True, exist_ok=True)
        excl_path.write_text(json.dumps({
            "schema_version": 1,
            "updated_at": "2026-12-28T00:00:00Z",
            "lots": {
                "1-97100002": {
                    "vin": "WA1EAAFY3R2007102",
                    "seller": "Metro Auto Sales",
                    "seller_approved": False,
                    "seller_status": "non_insurer",
                    "sale_doc": "Salvage (OH)",
                    "export_ok": True,
                    "loss_type": None,
                    "secondary_damage": None,
                    "secondary_checked": False,
                    "checked_at": "2026-12-28T00:00:00Z",
                },
            },
        }), encoding="utf-8")

        raw_tsv = self.tmp / "raw_c2.tsv"
        raw_tsv.write_text(
            "# all=3 observed_at=2026-12-28T11:30:00Z\n"
            "lot_id\tvin\tyear\thp\tmileage\tseller\tseller_approved\tsale_doc\texport_ok\tlocation\tdamage\tstatus\test\tauction_start\tbid\tbuy_now\tsale_status\n"
            # 1) Insurer in raw.tsv + truncated location `Columb...`; details.tsv has empty seller/sale_doc and full location
            "1-97100001\tWA1EAAFY1R2007101\t2024\t261HP\t18,000 mi Actual\tGeico\tyes\tSalvage (OH)\tyes\tColumb...\tFront end\tRun and Drive\t$12,000 - $17,000\t2026-12-30 14:30 GMT\t$500\t\tupcoming\n"
            # 2) Existing watching lot 0-46616776 (insurer in registry/lots/), raw has seller=---, details has empty seller/sale_doc/location
            "0-46616776\tWA1EAAFY0R2054190\t2024\t261HP\t15,200 mi Actual\t---\t?\tSalvage (MA)\tyes\tBoston South (MA)\tLeft front\tRun and Drive\t$12,740 - $19,430\t2026-12-30 14:30 GMT\t$500\t\tupcoming\n"
            # 3) Lot with hidden Rollover in details.tsv and empty seller cell -> must NOT erase existing dealer in excluded_lots.json!
            "1-97100002\tWA1EAAFY3R2007102\t2024\t261HP\t20,000 mi Actual\t---\t?\tSalvage (OH)\tyes\tCleveland (OH)\tFront end\tRun and Drive\t$12,000 - $17,000\t2026-12-30 14:30 GMT\t$500\t\tupcoming\n",
            encoding="utf-8",
        )
        det_tsv = self.tmp / "det_c2.tsv"
        det_tsv.write_text(
            "lot_id\tvin\tseller\tseller_approved\tsale_doc\texport_ok\tlocation\tloss_type\tprimary_damage\tsecondary_damage\tvehicle_status\tairbags\tkeys\n"
            "1-97100001\tWA1EAAFY1R2007101\t\t\t\t\tColumbus (OH)\tCollision\tFront end\tNone\tRun and Drive\tIntact\tPresent\n"
            "0-46616776\tWA1EAAFY0R2054190\t\t\t\t\t\tCollision\tLeft front\tNone\tRun and Drive\tIntact\tPresent\n"
            "1-97100002\tWA1EAAFY3R2007102\t\t\t\t\t\tRollover\tFront end\tNone\tRun and Drive\tIntact\tPresent\n",
            encoding="utf-8",
        )
        build_out = self.tmp / "build_c2.json"
        self.assertEqual(
            monitor.main([
                "--repo-root", str(self.tmp), "build",
                "--search", "audi-q5-2021-2024",
                "--raw", str(raw_tsv),
                "--details", str(det_tsv),
                "--update-cache",
                "--vpic-mode", "off",
                "--out", str(build_out),
            ]),
            monitor.EXIT_OK,
        )
        rep = json.loads(build_out.read_text(encoding="utf-8"))
        by_id = {x["lot_id"]: x for x in rep["passing"]}
        # 1-97100001 preserved Geico & Salvage (OH) from raw.tsv and replaced truncated location!
        self.assertEqual(by_id["1-97100001"]["seller"], "Geico")
        self.assertEqual(by_id["1-97100001"]["seller_status"], "insurer")
        self.assertEqual(by_id["1-97100001"]["sale_doc"], "Salvage (OH)")
        self.assertEqual(by_id["1-97100001"]["location"], "Columbus (OH)")
        # 0-46616776 preserved Arbella Insurance Company from registry/lots/ and location from raw.tsv!
        self.assertEqual(by_id["0-46616776"]["seller"], "Arbella Insurance Company")
        self.assertEqual(by_id["0-46616776"]["seller_status"], "insurer")
        self.assertEqual(by_id["0-46616776"]["location"], "Boston South (MA)")
        # Build emits excluded_cache_delta preserving existing Metro Auto Sales / non_insurer while adding loss_type=Rollover!
        self.assertEqual(rep["excluded_cache_delta"]["1-97100002"]["seller"], "Metro Auto Sales")
        self.assertEqual(rep["excluded_cache_delta"]["1-97100002"]["seller_status"], "non_insurer")
        self.assertEqual(rep["excluded_cache_delta"]["1-97100002"]["loss_type"], "Rollover")
        # Disk file untouched until publish merges the delta
        self.assertIsNone(json.loads(excl_path.read_text(encoding="utf-8"))["lots"]["1-97100002"]["loss_type"])
        self.assertEqual(
            monitor.main(["--repo-root", str(self.tmp), "publish", "--report", str(build_out)]),
            monitor.EXIT_OK,
        )
        excl_after = json.loads(excl_path.read_text(encoding="utf-8"))["lots"]["1-97100002"]
        self.assertEqual(excl_after["seller"], "Metro Auto Sales")
        self.assertEqual(excl_after["seller_status"], "non_insurer")
        self.assertEqual(excl_after["loss_type"], "Rollover")

    def test_c3_unknown_sale_status_preserves_existing_auction_state_and_defaults_new_to_upcoming(self) -> None:
        # Unit checks for normalize_sale_status and _map_sale_status_to_auction_state
        self.assertEqual(monitor_io.normalize_sale_status("Timed auction"), "upcoming")
        self.assertEqual(monitor_io.normalize_sale_status("Future"), "upcoming")
        self.assertEqual(monitor_io.normalize_sale_status("Buy Now"), "upcoming")
        self.assertEqual(monitor_io.normalize_sale_status("Weird unrecognized badge"), "unknown")
        self.assertIsNone(monitor._map_sale_status_to_auction_state(None))
        self.assertIsNone(monitor._map_sale_status_to_auction_state(""))
        self.assertIsNone(monitor._map_sale_status_to_auction_state("unknown"))
        self.assertIsNone(monitor._map_sale_status_to_auction_state("unrecognized"))
        self.assertEqual(monitor._map_sale_status_to_auction_state("upcoming"), "upcoming")
        self.assertEqual(monitor._map_sale_status_to_auction_state("archived"), "pending_result")

        # Set 3 existing lots to pending_result, not_sold, and live
        self.assertEqual(reg.main(["--repo-root", str(self.tmp), "decide", "--lot", "0-46616776", "--decision", "watching", "--auction-state", "pending_result"]), 0)
        self.assertEqual(reg.main(["--repo-root", str(self.tmp), "decide", "--lot", "0-46473155", "--decision", "watching", "--auction-state", "not_sold"]), 0)
        self.assertEqual(reg.main(["--repo-root", str(self.tmp), "decide", "--lot", "1-70783406", "--decision", "watching", "--auction-state", "live"]), 0)

        raw_p = self.tmp / "raw_c3.json"
        raw_p.write_text(json.dumps({
            "schema_version": 1, "status": "ok", "search_url": "x",
            "observed_at": "2026-12-28T12:00:00Z", "counter_after": 4,
            "lots": [
                {
                    "lot_id": "0-46616776", "vin": "WA1EAAFY0R2054190", "year": 2024, "horsepower": 261,
                    "mileage_k": 15, "seller": "Arbella Insurance Company", "seller_approved": True,
                    "sale_doc": "Salvage (MA)", "export_ok": True, "damage": "Front end",
                    "secondary_damage": "None", "status": "Run and Drive", "sale_status": "unknown",
                },
                {
                    "lot_id": "0-46473155", "vin": "WA1BAAFY6M2096293", "year": 2021, "horsepower": 261,
                    "mileage_k": 35, "seller": "State Farm Group Insurance", "seller_approved": True,
                    "sale_doc": "Salvage (MO)", "export_ok": True, "damage": "Front end",
                    "secondary_damage": "None", "status": "Run and Drive", "sale_status": "",
                },
                {
                    "lot_id": "1-70783406", "vin": "WA1GAAFY1R2000111", "year": 2024, "horsepower": 261,
                    "mileage_k": 18, "seller": "Geico", "seller_approved": True,
                    "sale_doc": "Salvage (OH)", "export_ok": True, "damage": "Front end",
                    "secondary_damage": "None", "status": "Run and Drive", "sale_status": "unknown",
                },
                # Brand-new lot with sale_status=unknown -> must initialize as "upcoming"
                {
                    "lot_id": "1-97200001", "vin": "WA1CAAFY5R2007201", "year": 2024, "horsepower": 261,
                    "mileage_k": 20, "seller": "Geico", "seller_approved": True,
                    "sale_doc": "Salvage (OH)", "export_ok": True, "damage": "Front end",
                    "secondary_damage": "None", "status": "Run and Drive", "sale_status": "unknown",
                },
            ],
        }), encoding="utf-8")
        rep_p = self.tmp / "build_c3.json"
        self.assertEqual(monitor.main(["--repo-root", str(self.tmp), "build", "--search", "audi-q5-2021-2024", "--raw", str(raw_p), "--vpic-mode", "off", "--out", str(rep_p)]), 0)
        self.assertEqual(monitor.main(["--repo-root", str(self.tmp), "publish", "--report", str(rep_p)]), 0)

        lots_after = reg.load_all_lots(self.tmp)
        self.assertEqual(lots_after["0-46616776"]["auction_state"], "pending_result")
        self.assertEqual(lots_after["0-46473155"]["auction_state"], "not_sold")
        self.assertEqual(lots_after["1-70783406"]["auction_state"], "live")
        self.assertEqual(lots_after["1-97200001"]["auction_state"], "upcoming")
        self.assertEqual(reg.main(["--repo-root", str(self.tmp), "audit"]), 0)

    def test_c6_unknown_vin_no_fabricated_body_drive_and_passes_audit(self) -> None:
        raw_p = self.tmp / "raw_c6.json"
        raw_p.write_text(json.dumps({
            "schema_version": 1, "status": "ok", "search_url": "x",
            "observed_at": "2026-12-28T12:15:00Z", "counter_after": 1,
            "lots": [{
                "lot_id": "1-97300001", "vin": "WA1ZZAFY5R2007301", "year": 2024, "horsepower": 261,
                "mileage_k": 22, "seller": "Geico", "seller_approved": True,
                "sale_doc": "Salvage (OH)", "export_ok": True, "location": "Columbus (OH)",
                "damage": "Front end", "secondary_damage": "None", "status": "Run and Drive",
                "auction_start_gmt": "2026-12-30 14:30", "current_bid_usd": 500, "sale_status": "upcoming",
            }],
        }), encoding="utf-8")
        rep_p = self.tmp / "build_c6.json"
        self.assertEqual(monitor.main(["--repo-root", str(self.tmp), "build", "--search", "audi-q5-2021-2024", "--raw", str(raw_p), "--vpic-mode", "off", "--out", str(rep_p)]), 0)
        self.assertEqual(monitor.main(["--repo-root", str(self.tmp), "publish", "--report", str(rep_p)]), 0)

        veh = reg.load_all_vehicles(self.tmp)["WA1ZZAFY5R2007301"]
        self.assertEqual(veh["vehicle"]["trim"], "unknown")
        self.assertIsNone(veh["vehicle"]["body"])
        self.assertIsNone(veh["vehicle"]["drive"])
        self.assertNotIn("body", veh["provenance"])
        self.assertNotIn("drive", veh["provenance"])
        self.assertEqual(reg.main(["--repo-root", str(self.tmp), "audit"]), 0)

    def test_c7_monotonic_passport_override_and_named_insurer_preservation(self) -> None:
        # 1) Seed VIN `WA1AAAFY5R2007401` (local high rule = Premium 45 TFSI, rank 40)
        #    with confirmed `owner` (rank 80) passport `trim: Prestige`!
        vin_override = "WA1AAAFY5R2007401"
        v_ov = reg.create_vehicle(
            vin=vin_override, line="audi-q5-2021-2024", make="Audi", model="Q5", year=2024,
            trim="Prestige", engine="45 TFSI", body="SUV", drive="AWD",
            observed_at="2026-12-27T10:00:00Z", source="owner", actor="owner", evidence="Monroney sticker",
        )
        l_ov = {
            "schema_version": 3, "entity": "lot", "lot_id": "1-97400001", "vin": vin_override, "line": "audi-q5-2021-2024",
            "platform": "Copart", "url": "https://bid.cars/en/lot/1-97400001",
            "first_seen_at": "2026-12-27T10:00:00Z", "last_seen_at": "2026-12-27T10:00:00Z", "first_snapshot": None,
            "auction_state": "upcoming", "decision": "watching", "decision_reason": None, "decision_at": None,
            "v_limit_usd": None, "counteroffer_usd": None,
            "listing": {
                "mileage_k": 20, "mileage_conf": 100, "odometer_status": "Actual",
                "seller": "State Farm Group Insurance", "seller_approved": True, "seller_status": "insurer",
                "sale_doc": "CT (Ohio)", "export_ok": True, "location": "Columbus (OH)",
                "damage": "Front end", "secondary_damage": "None", "secondary_checked": True,
                "vehicle_status": "Run and Drive", "airbags": "Intact", "keys": "Present",
                "est_min_usd": 12000, "est_max_usd": 17000, "auction_start_gmt": "2026-12-30 14:30",
                "current_bid_usd": 500, "buy_now_usd": None, "open_questions": [],
            },
            "media": None, "history": None, "repair": None, "value": None,
        }
        reg.save_vehicle_card(self.tmp, v_ov, [l_ov])
        reg.save_lot_card(self.tmp, l_ov, v_ov, sibling_lots=[l_ov])

        # Also verify line mismatch guard in _apply_vehicle_passport_override
        common_rules, q5_search, q5_rules = monitor.load_configs(self.tmp, "audi-q5-2021-2024")
        d_high = domain_rules.decode_vin(vin_override, q5_rules, horsepower=261)
        self.assertEqual(d_high["trim"], "Premium")
        d_wrong_line = monitor._apply_vehicle_passport_override(
            d_high,
            {"line": "audi-q3-2021-2024", "trim": "Prestige", "provenance": {"trim": {"source": "owner"}}},
            q5_rules,
            line="audi-q5-2021-2024",
        )
        self.assertEqual(d_wrong_line["trim"], "Premium")

        # Raw search has `No information` + `seller_approved=True` + Clean Title `CT (Ohio)` on 1-97400001:
        # MUST keep State Farm (insurer, NOT excluded as seller_no_info_clean_title!) AND override trim to Prestige 45 TFSI!
        raw_p = self.tmp / "raw_c7.json"
        raw_p.write_text(json.dumps({
            "schema_version": 1, "status": "ok", "search_url": "x",
            "observed_at": "2026-12-28T12:30:00Z", "counter_after": 1,
            "lots": [{
                "lot_id": "1-97400001", "vin": vin_override, "year": 2024, "horsepower": 261,
                "mileage_k": 20, "seller": "No information", "seller_approved": True,
                "sale_doc": "CT (Ohio)", "export_ok": True, "location": "Columbus (OH)",
                "damage": "Front end", "secondary_damage": "None", "status": "Run and Drive",
                "auction_start_gmt": "2026-12-30 14:30", "current_bid_usd": 600, "sale_status": "upcoming",
            }],
        }), encoding="utf-8")
        rep_p = self.tmp / "build_c7.json"
        self.assertEqual(
            monitor.main([
                "--repo-root", str(self.tmp), "build",
                "--search", "audi-q5-2021-2024",
                "--raw", str(raw_p),
                "--vpic-mode", "off",
                "--out", str(rep_p),
            ]),
            monitor.EXIT_OK,
        )
        rep = json.loads(rep_p.read_text(encoding="utf-8"))
        self.assertEqual(rep["passed_count"], 1)
        self.assertEqual(rep["excluded_by_reason"], {})
        lot = rep["passing"][0]
        self.assertEqual(lot["trim"], "Prestige 45 TFSI")
        self.assertEqual(lot["_meta"]["decode_source"], "vehicle_passport")
        self.assertEqual(lot["seller"], "State Farm Group Insurance")
        self.assertEqual(lot["seller_status"], "insurer")
        self.assertIn("check_doc", lot["_meta"]["flags"])

    def test_c8_structural_validation_gaps_and_row_status_separation(self) -> None:
        import contextlib
        import io

        def run_cli(subcmd: str, raw_path: Path, det_path: Path | None = None) -> tuple[int, dict]:
            argv = [
                "--repo-root", str(self.tmp), subcmd,
                "--search", "audi-q5-2021-2024",
                "--raw", str(raw_path),
                "--vpic-mode", "off",
            ]
            if det_path is not None:
                argv.extend(["--details", str(det_path)])
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = monitor.main(argv)
            return rc, json.loads(buf.getvalue())

        raw_ok = self.tmp / "raw_c8_ok.tsv"
        raw_ok.write_text(
            "# all=1 observed_at=2026-12-28T13:00:00Z\n"
            "lot_id\tvin\tyear\thp\tmileage\tseller\tseller_approved\tsale_doc\texport_ok\tlocation\tdamage\tstatus\test\tauction_start\tbid\tbuy_now\tsale_status\n"
            "1-97500001\tWA1CAAFY5R2007501\t2024\t261HP\t18,000 mi Actual\t---\t?\tSalvage (OH)\tyes\tColumbus (OH)\tFront end\tRun and Drive\t$12,000 - $17,000\t2026-12-30 14:30 GMT\t$500\t\tupcoming\n",
            encoding="utf-8",
        )

        # 1) details.tsv with row_status=not_found passes; row_status=404 and row_status=not-found -> EXIT_LAYOUT (4)
        det_nf = self.tmp / "det_c8_nf.tsv"
        det_nf.write_text(
            "lot_id\tvin\trow_status\tvehicle_status\n"
            "1-97500001\tWA1CAAFY5R2007501\tnot_found\t\n",
            encoding="utf-8",
        )
        rc, out = run_cli("build", raw_ok, det_nf)
        self.assertEqual(rc, monitor.EXIT_OK)
        self.assertEqual(out["details_not_found"], ["1-97500001"])

        for bad_rs in ("404", "not-found", "Run and Drive"):
            det_bad_rs = self.tmp / f"det_c8_bad_{bad_rs.replace(' ', '_')}.tsv"
            det_bad_rs.write_text(
                "lot_id\tvin\trow_status\tvehicle_status\n"
                f"1-97500001\tWA1CAAFY5R2007501\t{bad_rs}\t\n",
                encoding="utf-8",
            )
            rc, out = run_cli("build", raw_ok, det_bad_rs)
            self.assertEqual(rc, monitor.EXIT_LAYOUT, bad_rs)
            self.assertEqual(out["status"], "layout_error", bad_rs)

        # Deprecated `status` column in details.tsv -> EXIT_LAYOUT (4) with hint
        det_old_status = self.tmp / "det_c8_old_status.tsv"
        det_old_status.write_text(
            "lot_id\tvin\tseller\tseller_approved\tsecondary_damage\tstatus\n"
            "1-97500001\tWA1CAAFY5R2007501\tGeico\tyes\tNone\tRun and Drive\n",
            encoding="utf-8",
        )
        rc, out = run_cli("build", raw_ok, det_old_status)
        self.assertEqual(rc, monitor.EXIT_LAYOUT)
        self.assertIn("row_status", out["reason"])
        self.assertIn("vehicle_status", out["reason"])

        # JSON details accepts optional `row_status` alias when `status` is omitted
        det_json_alias = self.tmp / "det_c8_alias.json"
        det_json_alias.write_text(json.dumps({
            "schema_version": 1,
            "lots": [{"lot_id": "1-97500001", "row_status": "not_found"}],
        }), encoding="utf-8")
        rc, out = run_cli("build", raw_ok, det_json_alias)
        self.assertEqual(rc, monitor.EXIT_OK)
        self.assertEqual(out["details_not_found"], ["1-97500001"])

        # 2) Mismatched detail.vin != raw.vin (even though valid 17-char VIN) -> EXIT_LAYOUT (4)
        det_vin_mis = self.tmp / "det_c8_vin_mis.tsv"
        det_vin_mis.write_text(
            "lot_id\tvin\tseller\tseller_approved\tsecondary_damage\tvehicle_status\n"
            "1-97500001\tWA1EAAFY9R2099999\tGeico\tyes\tNone\tRun and Drive\n",
            encoding="utf-8",
        )
        rc, out = run_cli("build", raw_ok, det_vin_mis)
        self.assertEqual(rc, monitor.EXIT_LAYOUT)
        self.assertIn("несовпадение `vin`", out["reason"])

        # 3) Double Tab and trailing Tab in details.tsv header -> EXIT_LAYOUT (4)
        for fname, hdr, row in [
            ("det_c8_dbl_tab.tsv", "lot_id\t\tvin\tsecondary_damage", "1-97500001\t\tWA1CAAFY5R2007501\tNone"),
            ("det_c8_trail_tab.tsv", "lot_id\tvin\tsecondary_damage\t", "1-97500001\tWA1CAAFY5R2007501\tNone\t"),
        ]:
            p = self.tmp / fname
            p.write_text(f"{hdr}\n{row}\n", encoding="utf-8")
            rc, out = run_cli("build", raw_ok, p)
            self.assertEqual(rc, monitor.EXIT_LAYOUT, fname)
            self.assertEqual(out["status"], "layout_error", fname)

        # 4) Broken `# all=abc`, broken `observed_at` (TSV & JSON), duplicate `lot_id`, bad `schema_version` -> EXIT_LAYOUT (4)
        raw_bad_all = self.tmp / "raw_c8_bad_all.tsv"
        raw_bad_all.write_text(
            "# all=abc observed_at=2026-12-28T13:00:00Z\n"
            "lot_id\tvin\tmileage\n"
            "1-97500001\tWA1CAAFY5R2007501\t18k\n",
            encoding="utf-8",
        )
        raw_bad_obs_tsv = self.tmp / "raw_c8_bad_obs.tsv"
        raw_bad_obs_tsv.write_text(
            "# all=1 observed_at=not-a-timestamp\n"
            "lot_id\tvin\tmileage\n"
            "1-97500001\tWA1CAAFY5R2007501\t18k\n",
            encoding="utf-8",
        )
        raw_bad_obs_json = self.tmp / "raw_c8_bad_obs.json"
        raw_bad_obs_json.write_text(json.dumps({
            "schema_version": 1, "status": "ok", "search_url": "x",
            "observed_at": "2026-99-99T00:00:00Z", "counter_after": 0, "lots": [],
        }), encoding="utf-8")
        raw_dup_lid = self.tmp / "raw_c8_dup_lid.tsv"
        raw_dup_lid.write_text(
            "# all=1 observed_at=2026-12-28T13:00:00Z\n"
            "lot_id\tvin\tmileage\tseller\tseller_approved\tsale_doc\n"
            "1-97500001\tWA1CAAFY5R2007501\t18k\tGeico\tyes\tSalvage (OH)\n"
            "1-97500001\tWA1CAAFY5R2007501\t18k\tGeico\tyes\tSalvage (OH)\n",
            encoding="utf-8",
        )
        raw_bad_sv = self.tmp / "raw_c8_bad_sv.json"
        raw_bad_sv.write_text(json.dumps({
            "schema_version": 99, "status": "ok", "search_url": "x",
            "observed_at": "2026-12-28T13:00:00Z", "counter_after": 0, "lots": [],
        }), encoding="utf-8")

        for p in (raw_bad_all, raw_bad_obs_tsv, raw_bad_obs_json, raw_dup_lid, raw_bad_sv):
            for subcmd in ("plan", "build"):
                rc, out = run_cli(subcmd, p)
                self.assertEqual(rc, monitor.EXIT_LAYOUT, f"{subcmd} on {p.name}")
                self.assertEqual(out["status"], "layout_error", f"{subcmd} on {p.name}")

        # 5) JSON --raw without `counter_after` -> EXIT_INCOMPLETE (2)
        raw_no_counter = self.tmp / "raw_c8_no_counter.json"
        raw_no_counter.write_text(json.dumps({
            "schema_version": 1, "status": "ok", "search_url": "x",
            "observed_at": "2026-12-28T13:00:00Z", "lots": [],
        }), encoding="utf-8")
        for subcmd in ("plan", "build"):
            rc, out = run_cli(subcmd, raw_no_counter)
            self.assertEqual(rc, monitor.EXIT_INCOMPLETE, subcmd)
            self.assertEqual(out["status"], "incomplete", subcmd)

    def test_c9_seller_word_boundaries(self) -> None:
        common_rules, _, _ = monitor.load_configs(self.tmp, "audi-q5-2021-2024")
        # Real insurers whose names contain non-insurer substrings (`avis`, `bank`) must NOT be excluded!
        for name in (
            "Davis Insurance Company",
            "Travis Casualty Insurance",
            "Fairbanks Mutual Insurance",
        ):
            with self.subTest(insurer=name):
                ev = monitor.evaluate_seller(name, True, "salvage", common_rules)
                self.assertEqual(ev["decision"], "keep")
                self.assertEqual(ev["seller_status"], "insurer")

        # Real non-insurers (single-word and multi-word keywords) MUST still be excluded!
        for name in (
            "Avis Car Rental",
            "First National Bank",
            "Auto Sales LLC",
            "Metro Auto Group",
            "Navy Federal Credit Union",
        ):
            with self.subTest(non_insurer=name):
                ev = monitor.evaluate_seller(name, True, "salvage", common_rules)
                self.assertEqual(ev["decision"], "exclude")
                self.assertEqual(ev["seller_status"], "non_insurer")

    def test_c10_c11_dates_filters_year_conflict_and_audit_checks(self) -> None:
        import contextlib
        import io
        from datetime import datetime, timezone

        # 1) normalize_auction_start_gmt: ISO numeric offsets, 4-digit GMT/UTC offsets, garbage -> None
        ref_dec = datetime(2026, 12, 28, 12, 0, tzinfo=timezone.utc)
        self.assertEqual(monitor_io.normalize_auction_start_gmt("2026-12-28T14:30:00+04:00", ref_dt=ref_dec), "2026-12-28 10:30")
        self.assertEqual(monitor_io.normalize_auction_start_gmt("2026-12-28 14:30 -05:00", ref_dt=ref_dec), "2026-12-28 19:30")
        self.assertEqual(monitor_io.normalize_auction_start_gmt("2026-12-28 14:30 GMT+0400", ref_dt=ref_dec), "2026-12-28 10:30")
        self.assertEqual(monitor_io.normalize_auction_start_gmt("2026-12-28 14:30 UTC-0500", ref_dt=ref_dec), "2026-12-28 19:30")
        self.assertEqual(monitor_io.normalize_auction_start_gmt("Mon 28 Dec, 18:30 GMT+0400", ref_dt=ref_dec), "2026-12-28 14:30")
        self.assertIsNone(monitor_io.normalize_auction_start_gmt("Tomorrow 10am", ref_dt=ref_dec))
        self.assertIsNone(monitor_io.normalize_auction_start_gmt("2026-02-30 14:30 GMT", ref_dt=ref_dec))

        # 2) check_search_vehicle_filters: min odometer bound + engine="unknown" guard
        common_rules, q5_search, q5_rules = monitor.load_configs(self.tmp, "audi-q5-2021-2024")
        scfg_min = json.loads(json.dumps(q5_search))
        scfg_min["site"]["odometer_mi"] = [10000, 75000]
        dec_unk_eng = {"trim": "Premium", "engine": "unknown", "body": "SUV", "drive": "AWD"}
        self.assertEqual(domain_rules.check_search_vehicle_filters(dec_unk_eng, scfg_min, 2024, 5), "mileage_under_min:5k")
        self.assertIsNone(domain_rules.check_search_vehicle_filters(dec_unk_eng, scfg_min, 2024, 10))

        # 3) evaluate_lots: seller="any" skips insurer exclusion + year conflict warns and uses VIN year
        scfg_any = json.loads(json.dumps(q5_search))
        scfg_any["seller"] = "any"
        raw_any = {
            "observed_at": "2026-12-28T13:30:00Z",
            "lots": [{
                "lot_id": "1-97600001", "vin": "WA1EAAFY5R2007601", "year": 2023,  # VIN pos10='R' -> 2024!
                "horsepower": 261, "mileage_k": 20, "seller": "Metro Auto Sales", "seller_approved": False,
                "sale_doc": "Salvage (OH)", "export_ok": True, "damage": "Front end",
                "secondary_damage": "None", "status": "Run and Drive", "sale_status": "upcoming",
            }],
        }
        empty_reg = {"lots": {}, "vins": {}, "vehicle_passports": {}, "facts": {}, "excluded_cache": {"lots": {}}}
        ev_any = monitor.evaluate_lots(raw_any, common_rules, scfg_any, q5_rules, empty_reg, vpic_mode="off")
        self.assertEqual(ev_any["passed_count"], 1)
        lot_any = ev_any["passing"][0]
        self.assertEqual(lot_any["year"], 2024)  # VIN year takes priority over conflicting listing year 2023
        self.assertIn("vin_year_mismatch", lot_any["_meta"]["flags"])
        self.assertTrue(any("Конфликт года выпуска" in w for w in lot_any["_meta"]["vin_warnings"]))

        # 4) monitor.py audit catches broken regex in rules/common.yaml, rules/<line>.yaml errors,
        #    and broken state/excluded_lots.json / vpic_cache.json / CSV header
        prev_csv = self.tmp / "snapshots" / "audi-q5-2021-2024" / "2026-12-22T0706Z.csv"
        lines_prev = prev_csv.read_text(encoding="utf-8").splitlines()
        prev_csv.write_text("\n".join([lines_prev[0]] + sorted(lines_prev[1:])) + "\n", encoding="utf-8", newline="\n")

        def run_audit() -> tuple[int, dict]:
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = monitor.main(["--repo-root", str(self.tmp), "audit", "--offline"])
            return rc, json.loads(buf.getvalue())

        rc_clean, out_clean = run_audit()
        self.assertEqual(rc_clean, monitor.EXIT_OK, out_clean)

        # 4a) Broken regex in rules/common.yaml
        common_p = self.tmp / "rules" / "common.yaml"
        orig_common = common_p.read_text(encoding="utf-8")
        common_p.write_text(orig_common.replace('"(?i)\\\\bjunk\\\\b"', '"(?i)[unclosed"'), encoding="utf-8", newline="\n")
        rc_rx, out_rx = run_audit()
        self.assertEqual(rc_rx, monitor.EXIT_AUDIT_FAIL)
        self.assertTrue(any("invalid regex" in e for e in out_rx["errors"]), out_rx["errors"])
        common_p.write_text(orig_common, encoding="utf-8", newline="\n")

        # 4b) Broken rules/<line>.yaml (`vin_map` key length mismatch & invalid confidence)
        q5_rules_p = self.tmp / "rules" / "audi-q5-2021-2024.yaml"
        orig_q5_rules = q5_rules_p.read_text(encoding="utf-8")
        q5_rules_p.write_text(
            orig_q5_rules.replace("  AA:\n    trim: Premium\n", "  AAA:\n    trim: Premium\n").replace("confidence: high", "confidence: super_high", 1),
            encoding="utf-8",
            newline="\n",
        )
        rc_mr, out_mr = run_audit()
        self.assertEqual(rc_mr, monitor.EXIT_AUDIT_FAIL)
        self.assertTrue(any("len(vin_positions)" in e for e in out_mr["errors"]), out_mr["errors"])
        self.assertTrue(any("super_high" in e for e in out_mr["errors"]), out_mr["errors"])
        q5_rules_p.write_text(orig_q5_rules, encoding="utf-8", newline="\n")

        # 4c) Broken state/excluded_lots.json (invalid lot_id & invalid VIN)
        excl_p = self.tmp / "state" / "excluded_lots.json"
        excl_p.parent.mkdir(parents=True, exist_ok=True)
        excl_p.write_text(json.dumps({"schema_version": 1, "lots": {"BAD_ID": {"vin": "SHORT"}}}), encoding="utf-8")
        rc_ex, out_ex = run_audit()
        self.assertEqual(rc_ex, monitor.EXIT_AUDIT_FAIL)
        self.assertTrue(any("excluded_lots.json" in e for e in out_ex["errors"]), out_ex["errors"])
        excl_p.unlink()

        # 4d) Broken state/vpic_cache.json
        vpic_p = self.tmp / "state" / "vpic_cache.json"
        vpic_p.write_text("{broken json", encoding="utf-8")
        rc_vp, out_vp = run_audit()
        self.assertEqual(rc_vp, monitor.EXIT_AUDIT_FAIL)
        self.assertTrue(any("vpic_cache.json" in e for e in out_vp["errors"]), out_vp["errors"])
        vpic_p.unlink()

        # 4e) Unexpected CSV snapshot column
        bad_snap = self.tmp / "snapshots" / "audi-q5-2021-2024" / "2026-12-28T1300Z.csv"
        bad_snap.write_text("lot_id,vin,mileage_k,mileage_conf,totally_unknown_col\n", encoding="utf-8", newline="\n")
        rc_csv, out_csv = run_audit()
        self.assertEqual(rc_csv, monitor.EXIT_AUDIT_FAIL)
        self.assertTrue(any("unexpected CSV columns" in e for e in out_csv["errors"]), out_csv["errors"])
        bad_snap.unlink()

    def test_ast_monitor_has_no_subprocess_or_git_calls(self) -> None:
        mon_path = REPO_ROOT / "tools" / "monitor.py"
        src = mon_path.read_text(encoding="utf-8")
        tree = ast.parse(src, filename=str(mon_path))

        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    self.assertNotEqual(alias.name.split(".")[0], "subprocess", "tools/monitor.py must not import subprocess")
            elif isinstance(node, ast.ImportFrom):
                self.assertNotEqual((node.module or "").split(".")[0], "subprocess", "tools/monitor.py must not import subprocess")
            elif isinstance(node, ast.FunctionDef):
                self.assertNotEqual(node.name, "run_cmd", "tools/monitor.py must not define run_cmd")
            elif isinstance(node, ast.Constant) and isinstance(node.value, str):
                self.assertNotIn(node.value, ("--no-git", "--no-push"), f"Forbidden git flag in monitor.py: {node.value}")
            elif isinstance(node, ast.List) and node.elts:
                first = node.elts[0]
                if isinstance(first, ast.Constant) and first.value == "git":
                    self.fail("tools/monitor.py must not construct git command lists")

    def test_plan_and_build_strictly_readonly_even_with_vpic_auto_and_errors(self) -> None:
        import contextlib
        import io
        from unittest import mock

        snap_dir = self.tmp / "snapshots" / "audi-q5-2021-2024"
        initial_snaps = sorted(p.name for p in snap_dir.glob("*.csv"))
        vpic_path = self.tmp / "state" / "vpic_cache.json"
        excl_path = self.tmp / "state" / "excluded_lots.json"
        self.assertFalse(vpic_path.exists())
        self.assertFalse(excl_path.exists())

        fake_vpic_row = {
            "ErrorCode": "0", "Make": "AUDI", "Model": "Q5", "ModelYear": "2024",
            "Series": "SUV", "Series2": "", "Trim": "quattro Prestige", "Trim2": "",
            "BodyClass": "Sport Utility Vehicle (SUV)/Multi-Purpose Vehicle (MPV)",
            "DriveType": "AWD/All-Wheel Drive", "EngineHP": "261",
            "FuelTypePrimary": "Gasoline", "FuelTypeSecondary": "", "ElectrificationLevel": "",
        }

        raw_ok = self.tmp / "raw_ro_ok.json"
        raw_ok.write_text(json.dumps({
            "schema_version": 1, "status": "ok", "search_url": "x",
            "observed_at": "2026-12-28T15:00:00Z", "counter_after": 2,
            "lots": [
                {
                    "lot_id": "1-98000001", "vin": "WA1ZZAFY5R2008001", "year": 2024, "horsepower": 261,
                    "mileage_k": 18, "seller": "Geico", "seller_approved": True,
                    "sale_doc": "Salvage (OH)", "export_ok": True, "damage": "Front end",
                    "secondary_damage": "None", "status": "Run and Drive", "sale_status": "upcoming",
                },
                {
                    "lot_id": "1-98000002", "vin": "WA1EAAFY7R2008002", "year": 2024, "horsepower": 261,
                    "mileage_k": 22, "seller": "---", "seller_approved": None,
                    "sale_doc": "Salvage (OH)", "export_ok": True, "damage": "Rear",
                    "status": "Run and Drive", "sale_status": "upcoming",
                },
            ],
        }), encoding="utf-8")
        det_ok = self.tmp / "det_ro_ok.json"
        det_ok.write_text(json.dumps({
            "schema_version": 1, "observed_at": "2026-12-28T15:01:00Z",
            "lots": [
                {"lot_id": "1-98000002", "status": "ok", "vin": "WA1EAAFY7R2008002", "seller": "Metro Auto Sales", "seller_approved": False, "sale_doc": "Salvage (OH)", "primary_damage": "Rear", "secondary_damage": "None"},
            ],
        }), encoding="utf-8")

        def assert_repo_untouched() -> None:
            self.assertEqual(sorted(p.name for p in snap_dir.glob("*.csv")), initial_snaps)
            self.assertFalse(vpic_path.exists())
            self.assertFalse(excl_path.exists())

        # 1) plan --vpic-mode auto MUST NOT write state/vpic_cache.json
        with mock.patch.object(monitor.vin_validator, "fetch_vpic_batch", return_value=[fake_vpic_row]):
            self.assertEqual(
                monitor.main([
                    "--repo-root", str(self.tmp), "plan",
                    "--search", "audi-q5-2021-2024", "--raw", str(raw_ok),
                    "--vpic-mode", "auto",
                ]),
                monitor.EXIT_OK,
            )
        assert_repo_untouched()

        # 2) build with errors 2 (incomplete), 3 (blocked), 4 (layout_error) MUST NOT touch disk
        for status_lbl, exp_rc in [("blocked", monitor.EXIT_BLOCKED), ("layout_error", monitor.EXIT_LAYOUT)]:
            bad_raw = self.tmp / f"raw_ro_{status_lbl}.json"
            bad_raw.write_text(json.dumps({"schema_version": 1, "status": status_lbl, "lots": []}), encoding="utf-8")
            self.assertEqual(
                monitor.main([
                    "--repo-root", str(self.tmp), "build",
                    "--search", "audi-q5-2021-2024", "--raw", str(bad_raw),
                    "--vpic-mode", "auto", "--write-snapshot", "--update-cache",
                ]),
                exp_rc,
            )
            assert_repo_untouched()

        with mock.patch.object(monitor.vin_validator, "fetch_vpic_batch", return_value=[fake_vpic_row]):
            # Incomplete (missing --details) -> EXIT_INCOMPLETE (2), untouched
            self.assertEqual(
                monitor.main([
                    "--repo-root", str(self.tmp), "build",
                    "--search", "audi-q5-2021-2024", "--raw", str(raw_ok),
                    "--vpic-mode", "auto", "--write-snapshot", "--update-cache",
                ]),
                monitor.EXIT_INCOMPLETE,
            )
            assert_repo_untouched()

            # 3) Successful build --vpic-mode auto --write-snapshot --update-cache STILL 100% read-only!
            build_out = self.tmp / "build_ro_ok.json"
            self.assertEqual(
                monitor.main([
                    "--repo-root", str(self.tmp), "build",
                    "--search", "audi-q5-2021-2024", "--raw", str(raw_ok), "--details", str(det_ok),
                    "--vpic-mode", "auto", "--write-snapshot", "--update-cache", "--out", str(build_out),
                ]),
                monitor.EXIT_OK,
            )
        assert_repo_untouched()

        # 4) publish writes snapshot, excluded_lots.json, and vpic_cache.json in one local step!
        buf_pub = io.StringIO()
        with contextlib.redirect_stdout(buf_pub):
            rc_pub = monitor.main([
                "--repo-root", str(self.tmp), "publish",
                "--report", str(build_out),
            ])
        self.assertEqual(rc_pub, monitor.EXIT_OK)
        pub = json.loads(buf_pub.getvalue())
        self.assertTrue(pub["snapshot_written"])
        self.assertTrue(pub["excluded_cache_updated"])
        self.assertTrue(pub["vpic_cache_updated"])
        self.assertTrue((self.tmp / pub["snapshot_path"]).is_file())
        self.assertTrue(vpic_path.is_file())
        self.assertTrue(excl_path.is_file())
        self.assertIn(pub["snapshot_path"], pub["modified_files"])
        self.assertIn("state/vpic_cache.json", pub["modified_files"])
        self.assertIn("state/excluded_lots.json", pub["modified_files"])

    def test_publish_dry_run_writes_nothing(self) -> None:
        import contextlib
        import io
        from unittest import mock

        snap_dir = self.tmp / "snapshots" / "audi-q5-2021-2024"
        initial_snaps = sorted(p.name for p in snap_dir.glob("*.csv"))
        vpic_path = self.tmp / "state" / "vpic_cache.json"
        excl_path = self.tmp / "state" / "excluded_lots.json"
        board_path = self.tmp / "BOARD.md"
        self.assertFalse(board_path.exists())

        fake_vpic_row = {
            "ErrorCode": "0", "Make": "AUDI", "Model": "Q5", "ModelYear": "2024",
            "Series": "SUV", "Series2": "", "Trim": "quattro Prestige", "Trim2": "",
            "BodyClass": "Sport Utility Vehicle (SUV)/Multi-Purpose Vehicle (MPV)",
            "DriveType": "AWD/All-Wheel Drive", "EngineHP": "261",
            "FuelTypePrimary": "Gasoline", "FuelTypeSecondary": "", "ElectrificationLevel": "",
        }
        raw_p = self.tmp / "raw_dry.json"
        raw_p.write_text(json.dumps({
            "schema_version": 1, "status": "ok", "search_url": "x",
            "observed_at": "2026-12-28T16:00:00Z", "counter_after": 2,
            "lots": [
                {
                    "lot_id": "1-98100001", "vin": "WA1ZZAFY5R2008101", "year": 2024, "horsepower": 261,
                    "mileage_k": 15, "seller": "Geico", "seller_approved": True,
                    "sale_doc": "Salvage (OH)", "export_ok": True, "damage": "Front end",
                    "secondary_damage": "None", "status": "Run and Drive", "sale_status": "upcoming",
                },
                {
                    "lot_id": "1-98100002", "vin": "WA1EAAFY7R2008102", "year": 2024, "horsepower": 261,
                    "mileage_k": 20, "seller": "---", "seller_approved": None,
                    "sale_doc": "Salvage (OH)", "export_ok": True, "damage": "Rear",
                    "status": "Run and Drive", "sale_status": "upcoming",
                },
            ],
        }), encoding="utf-8")
        det_p = self.tmp / "det_dry.json"
        det_p.write_text(json.dumps({
            "schema_version": 1, "observed_at": "2026-12-28T16:01:00Z",
            "lots": [
                {"lot_id": "1-98100002", "status": "ok", "vin": "WA1EAAFY7R2008102", "seller": "Metro Auto Sales", "seller_approved": False, "sale_doc": "Salvage (OH)", "primary_damage": "Rear", "secondary_damage": "None"},
            ],
        }), encoding="utf-8")
        build_p = self.tmp / "build_dry.json"
        with mock.patch.object(monitor.vin_validator, "fetch_vpic_batch", return_value=[fake_vpic_row]):
            self.assertEqual(
                monitor.main([
                    "--repo-root", str(self.tmp), "build",
                    "--search", "audi-q5-2021-2024", "--raw", str(raw_p), "--details", str(det_p),
                    "--vpic-mode", "auto", "--write-snapshot", "--update-cache", "--out", str(build_p),
                ]),
                monitor.EXIT_OK,
            )

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = monitor.main([
                "--repo-root", str(self.tmp), "publish",
                "--report", str(build_p), "--dry-run",
            ])
        self.assertEqual(rc, monitor.EXIT_OK)
        pub = json.loads(buf.getvalue())
        self.assertTrue(pub["dry_run"])
        self.assertFalse(pub["snapshot_written"])
        self.assertFalse(pub["excluded_cache_updated"])
        self.assertFalse(pub["vpic_cache_updated"])
        self.assertEqual(pub["modified_files"], [])
        self.assertEqual(sorted(p.name for p in snap_dir.glob("*.csv")), initial_snaps)
        self.assertFalse(vpic_path.exists())
        self.assertFalse(excl_path.exists())
        self.assertFalse((self.tmp / "state" / "monitor_runs.json").exists())
        self.assertFalse(board_path.exists())
        self.assertFalse((self.tmp / "registry" / "lots" / "audi-q5-2021-2024" / "1-98100001.md").exists())
        self.assertFalse((self.tmp / "registry" / "vehicles" / "audi-q5-2021-2024" / "WA1ZZAFY5R2008101.md").exists())

    def test_publish_relist_existing_vin_rerenders_old_sibling_and_tracks_modified_files(self) -> None:
        # Existing VIN `WA1GAAFY1R2000111` already has rejected lot `1-70783406` (passport won't change on relist!).
        old_lot_path = self.tmp / "registry" / "lots" / "audi-q5-2021-2024" / "1-70783406.md"
        old_lot_text = old_lot_path.read_text(encoding="utf-8") + "\n## Заметки\n\nРучная заметка на старом лоте.\n"
        old_lot_path.write_text(old_lot_text, encoding="utf-8", newline="\n")
        self.assertNotIn("1-99999999", old_lot_text)

        raw_p = self.tmp / "raw_relist.json"
        raw_p.write_text(json.dumps({
            "schema_version": 1, "status": "ok", "search_url": "x",
            "observed_at": "2026-12-28T17:00:00Z", "counter_after": 1,
            "lots": [{
                "lot_id": "1-99999999", "vin": "WA1GAAFY1R2000111", "year": 2024, "horsepower": 261,
                "mileage_k": 16, "seller": "Geico", "seller_approved": True,
                "sale_doc": "Salvage (OH)", "export_ok": True, "location": "Cleveland (OH)",
                "damage": "Front end", "secondary_damage": "None", "status": "Run and Drive",
                "auction_start_gmt": "2026-12-30 15:00", "current_bid_usd": 0, "sale_status": "upcoming",
            }],
        }), encoding="utf-8")
        build_p = self.tmp / "build_relist.json"
        pub_p = self.tmp / "pub_relist.json"
        self.assertEqual(
            monitor.main([
                "--repo-root", str(self.tmp), "build",
                "--search", "audi-q5-2021-2024", "--raw", str(raw_p),
                "--vpic-mode", "off", "--out", str(build_p),
            ]),
            monitor.EXIT_OK,
        )
        self.assertEqual(
            monitor.main([
                "--repo-root", str(self.tmp), "publish",
                "--report", str(build_p), "--out", str(pub_p),
            ]),
            monitor.EXIT_OK,
        )

        pub = json.loads(pub_p.read_text(encoding="utf-8"))
        self.assertEqual(pub["vehicles_created"], [])
        self.assertEqual(pub["lots_created"], ["1-99999999"])
        self.assertIn("registry/lots/audi-q5-2021-2024/1-70783406.md", pub["modified_files"])
        self.assertIn("registry/lots/audi-q5-2021-2024/1-99999999.md", pub["modified_files"])
        self.assertIn("registry/vehicles/audi-q5-2021-2024/WA1GAAFY1R2000111.md", pub["modified_files"])

        old_after = old_lot_path.read_text(encoding="utf-8")
        self.assertIn("Повторное выставление VIN (`relist`)", old_after)
        self.assertIn("1-99999999", old_after)
        self.assertIn("Ручная заметка на старом лоте.", old_after)

        new_after = (self.tmp / "registry" / "lots" / "audi-q5-2021-2024" / "1-99999999.md").read_text(encoding="utf-8")
        self.assertIn("1-70783406", new_after)
        self.assertEqual(reg.main(["--repo-root", str(self.tmp), "audit"]), 0)

    def test_snapshots_keyed_by_search_id_when_different_from_line(self) -> None:
        # Create a second search pointing at the same `line: audi-q5-2021-2024` with a distinct `id`
        q5_src = (self.tmp / "searches" / "audi-q5-2021-2024.yaml").read_text(encoding="utf-8")
        custom_search = re.sub(r"(?m)^id:\s+\S+", "id: audi-q5-low-mileage", q5_src)
        (self.tmp / "searches" / "audi-q5-low-mileage.yaml").write_text(custom_search, encoding="utf-8", newline="\n")

        raw_p = self.tmp / "raw_sid.json"
        raw_p.write_text(json.dumps({
            "schema_version": 1, "status": "ok", "search_url": "x",
            "observed_at": "2026-12-28T18:00:00Z", "counter_after": 1,
            "lots": [{
                "lot_id": "1-98200001", "vin": "WA1EAAFY5R2008201", "year": 2024, "horsepower": 261,
                "mileage_k": 12, "seller": "Geico", "seller_approved": True,
                "sale_doc": "Salvage (OH)", "export_ok": True, "location": "Columbus (OH)",
                "damage": "Front end", "secondary_damage": "None", "status": "Run and Drive",
                "auction_start_gmt": "2026-12-30 15:00", "current_bid_usd": 500, "sale_status": "upcoming",
            }],
        }), encoding="utf-8")
        build_p = self.tmp / "build_sid.json"
        pub_p = self.tmp / "pub_sid.json"
        self.assertEqual(
            monitor.main([
                "--repo-root", str(self.tmp), "build",
                "--search", "audi-q5-low-mileage", "--raw", str(raw_p),
                "--write-snapshot", "--skip-unchanged", "--vpic-mode", "off", "--out", str(build_p),
            ]),
            monitor.EXIT_OK,
        )
        rep = json.loads(build_p.read_text(encoding="utf-8"))
        self.assertEqual(rep["snapshot_path"], "snapshots/audi-q5-low-mileage/2026-12-28T1800Z.csv")
        self.assertFalse((self.tmp / rep["snapshot_path"]).exists())

        self.assertEqual(
            monitor.main([
                "--repo-root", str(self.tmp), "publish",
                "--report", str(build_p), "--out", str(pub_p),
            ]),
            monitor.EXIT_OK,
        )
        pub = json.loads(pub_p.read_text(encoding="utf-8"))
        self.assertTrue(pub["snapshot_written"])
        self.assertTrue((self.tmp / "snapshots" / "audi-q5-low-mileage" / "2026-12-28T1800Z.csv").is_file())
        self.assertIn("snapshots/audi-q5-low-mileage/2026-12-28T1800Z.csv", pub["modified_files"])

        # Fix prev snapshot sort order in temp repo so monitor audit passes cleanly
        prev_csv = self.tmp / "snapshots" / "audi-q5-2021-2024" / "2026-12-22T0706Z.csv"
        lines_prev = prev_csv.read_text(encoding="utf-8").splitlines()
        prev_csv.write_text("\n".join([lines_prev[0]] + sorted(lines_prev[1:])) + "\n", encoding="utf-8", newline="\n")
        self.assertEqual(monitor.main(["--repo-root", str(self.tmp), "audit", "--offline"]), monitor.EXIT_OK)

    def test_monitor_strict_soc_ast_and_source_invariants(self) -> None:
        import ast

        src_path = REPO_ROOT / "tools" / "monitor.py"
        source = src_path.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(src_path))

        imported_modules: set[str] = set()
        from_imported_tool_modules: set[str] = set()
        defined_funcs: set[str] = set()
        called_names: set[str] = set()
        disappeared_gatekeeper_calls: list[int] = []

        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    imported_modules.add(alias.name.split(".")[0])
            elif isinstance(node, ast.ImportFrom):
                if node.module:
                    mod_root = node.module.split(".")[0]
                    imported_modules.add(mod_root)
                    if mod_root in {"monitor_io", "domain_rules", "mini_yaml"}:
                        from_imported_tool_modules.add(mod_root)
            elif isinstance(node, ast.FunctionDef):
                defined_funcs.add(node.name)
            elif isinstance(node, ast.Call):
                fn = node.func
                fname: str | None = None
                if isinstance(fn, ast.Name):
                    fname = fn.id
                elif isinstance(fn, ast.Attribute):
                    fname = fn.attr
                if fname:
                    called_names.add(fname)
                if fname == "apply_public_auction_state":
                    all_arg_nodes = list(node.args) + [kw.value for kw in node.keywords]
                    for arg_n in all_arg_nodes:
                        if isinstance(arg_n, ast.Constant) and arg_n.value == "disappeared":
                            disappeared_gatekeeper_calls.append(getattr(node, "lineno", 0))

        self.assertNotIn("thumbs", imported_modules)
        self.assertNotIn("subprocess", imported_modules)
        self.assertIn("monitor_io", imported_modules)
        self.assertEqual(
            from_imported_tool_modules,
            set(),
            f"monitor.py must use qualified imports without proxy re-exports: {from_imported_tool_modules}",
        )
        self.assertNotIn("_format_vehicle_trim", defined_funcs, "monitor.py must use registry.trim_display instead of duplicating _format_vehicle_trim")

        # No proxy re-exports of extracted monitor_io parsers/validators or domain_rules functions/constants
        forbidden_reexports = {
            "load_raw_search_input",
            "load_raw_details_input",
            "validate_raw_search",
            "validate_raw_details",
            "normalize_auction_start_gmt",
            "normalize_sale_status",
            "_parse_mileage_str",
            "_parse_usd_int",
            "decode_vin",
            "classify_sale_doc",
            "check_damage_exclusions",
            "check_search_vehicle_filters",
            "evaluate_vehicle_criteria",
            "find_damage_exclusions",
            "LOT_ID_RE",
            "VIN_RE",
            "ISO3779_VIN_YEAR_CODES",
            "load_yaml_file",
        }
        leaked = sorted(sym for sym in forbidden_reexports if hasattr(monitor, sym))
        self.assertEqual(leaked, [], f"monitor.py must not proxy-re-export symbols: {leaked}")

        for code_name in ("EXIT_OK", "EXIT_ERROR", "EXIT_INCOMPLETE", "EXIT_BLOCKED", "EXIT_LAYOUT", "EXIT_AUDIT_FAIL"):
            self.assertEqual(getattr(monitor, code_name), getattr(monitor_io, code_name))

        forbidden_calls = {
            "load_scoring_config",
            "compute_lot_desire",
            "write_board",
            "render_board",
            "_d_sort_key",
            "_trim_display",
        }
        self.assertEqual(called_names & forbidden_calls, set(), f"Forbidden calls in monitor.py: {called_names & forbidden_calls}")
        self.assertEqual(disappeared_gatekeeper_calls, [], f"monitor.py must not pass 'disappeared' to apply_public_auction_state (lines {disappeared_gatekeeper_calls})")

        for forbidden_lit in ("current_resolved", "BOARD.md", "docs/thumbs", "thumbs_mode"):
            self.assertNotIn(forbidden_lit, source, f"Forbidden literal `{forbidden_lit}` found in tools/monitor.py")

    def test_audit_v2_p0_p1_p2_integrity_boundaries_and_parsers(self) -> None:
        import contextlib
        import io
        from unittest import mock
        import board
        import git_sync

        common = mini_yaml.load_yaml_file(REPO_ROOT / "rules" / "common.yaml")

        # 1) M-P0-1 + M-P1-6: Non-insurance Company, Updating, and expanded clean_patterns
        self.assertEqual(
            monitor.evaluate_seller("Non-insurance Company", True, "salvage", common)["decision"],
            "exclude",
        )
        self.assertEqual(
            monitor.evaluate_seller("Non-insurance Company", None, "salvage", common)["decision"],
            "exclude",
        )
        self.assertEqual(
            monitor.evaluate_seller("Updating", True, "salvage", common)["decision"],
            "needs_detail",
        )
        for clean_doc in (
            "Certificate of title (TX)",
            "Cert of title (PA)",
            "Dis/dlr/exp only clean title (CA)",
            "Regular (South Dakota)",
        ):
            self.assertEqual(domain_rules.classify_sale_doc(clean_doc, common), "clean", clean_doc)
        self.assertEqual(domain_rules.classify_sale_doc("Cert of title-salvage (OH)", common), "salvage")

        # 2) M-P1-4: _parse_usd_int with space/NBSP thousands and negative guard
        self.assertEqual(monitor_io._parse_usd_int("7 100 USD"), 7100)
        self.assertEqual(monitor_io._parse_usd_int("7\u00a0100"), 7100)
        self.assertEqual(monitor_io._parse_usd_int("$7,100.00"), 7100)
        self.assertEqual(monitor_io._parse_usd_int("$0"), 0)
        self.assertIsNone(monitor_io._parse_usd_int("-$100"))
        self.assertIsNone(monitor_io._parse_usd_int(-50))

        # 3) M-P1-5 + M-P1-4 diagnostics: raw fields (auction_start_raw, primary_damage, vehicle_status, airbags, keys)
        #    + invalid_vin_rows, missing_mileage_rows, unparsed_date_rows
        raw_p1 = self.tmp / "raw_p1_diag.json"
        raw_p1.write_text(json.dumps({
            "schema_version": 1, "status": "ok", "search_url": "x",
            "observed_at": "2027-01-01T14:00:00Z", "counter_after": 4,
            "lots": [
                {
                    "lot_id": "1-99100001", "vin": "WA1EAAFY0R2091001", "year": 2024, "horsepower": 261,
                    "mileage_k": 15, "seller": "Geico", "seller_approved": True,
                    "sale_doc": "Salvage (OH)", "export_ok": True, "location": "Columbus (OH)",
                    "primary_damage": "Rear", "secondary_damage": "None",
                    "vehicle_status": "Run and Drive", "airbags": "Intact", "keys": "Present",
                    "auction_start_raw": "2027-01-05 14:30 GMT", "current_bid_usd": 500, "sale_status": "upcoming",
                },
                {
                    "lot_id": "1-99100002", "vin": "BAD_VIN_123", "year": 2024, "mileage_k": 15,
                    "seller": "Geico", "seller_approved": True, "sale_doc": "Salvage (OH)",
                },
                {
                    "lot_id": "1-99100003", "vin": "WA1EAAFY2R2091002", "year": 2024, "horsepower": 261,
                    "mileage": "N/A", "seller": "Geico", "seller_approved": True, "sale_doc": "Salvage (OH)",
                },
                {
                    "lot_id": "1-99100004", "vin": "WA1EAAFY4R2091003", "year": 2024, "horsepower": 261,
                    "mileage_k": 18, "seller": "Geico", "seller_approved": True,
                    "sale_doc": "Salvage (OH)", "export_ok": True, "location": "Columbus (OH)",
                    "damage": "Front end", "secondary_damage": "None", "status": "Run and Drive",
                    "auction_start": "Jan 5, 14:30", "sale_status": "upcoming",
                },
            ],
        }), encoding="utf-8")
        buf_p1 = io.StringIO()
        with contextlib.redirect_stdout(buf_p1):
            rc_p1 = monitor.main([
                "--repo-root", str(self.tmp), "build",
                "--search", "audi-q5-2021-2024", "--raw", str(raw_p1),
                "--vpic-mode", "off",
            ])
        self.assertEqual(rc_p1, monitor.EXIT_OK)
        rep_p1 = json.loads(buf_p1.getvalue())
        by_id_p1 = {p["lot_id"]: p for p in rep_p1["passing"]}
        self.assertEqual(by_id_p1["1-99100001"]["damage"], "Rear")
        self.assertEqual(by_id_p1["1-99100001"]["status"], "Run and Drive")
        self.assertEqual(by_id_p1["1-99100001"]["auction_start_gmt"], "2027-01-05 14:30")
        self.assertEqual(by_id_p1["1-99100001"]["_meta"]["airbags"], "Intact")
        self.assertEqual(by_id_p1["1-99100001"]["_meta"]["keys"], "Present")
        self.assertEqual([r["lot_id"] for r in rep_p1["invalid_vin_rows"]], ["1-99100002"])
        self.assertEqual([r["lot_id"] for r in rep_p1["missing_mileage_rows"]], ["1-99100003"])
        self.assertEqual([r["lot_id"] for r in rep_p1["unparsed_date_rows"]], ["1-99100004"])

        # 4) M-P0-4: Location & named seller & est preservation across repeat runs without Step 3
        raw_loc1 = self.tmp / "raw_loc1.json"
        raw_loc1.write_text(json.dumps({
            "schema_version": 1, "status": "ok", "search_url": "x",
            "observed_at": "2027-01-01T14:10:00Z", "counter_after": 1,
            "lots": [{
                "lot_id": "1-99200001", "vin": "WA1EAAFY6R2092001", "year": 2024, "horsepower": 261,
                "mileage_k": 20, "seller": "Progressive Casualty Insurance", "seller_approved": True,
                "sale_doc": "Salvage (TX)", "export_ok": True, "location": "San Antonio (TX)",
                "damage": "Front end", "secondary_damage": "None", "status": "Run and Drive",
                "est_min_usd": 10000, "est_max_usd": 14000,
                "auction_start_gmt": "2027-01-06 15:00", "current_bid_usd": 1000, "sale_status": "upcoming",
            }],
        }), encoding="utf-8")
        b_loc1 = self.tmp / "b_loc1.json"
        self.assertEqual(
            monitor.main([
                "--repo-root", str(self.tmp), "build",
                "--search", "audi-q5-2021-2024", "--raw", str(raw_loc1),
                "--write-snapshot", "--vpic-mode", "off", "--out", str(b_loc1),
            ]),
            monitor.EXIT_OK,
        )
        self.assertEqual(monitor.main(["--repo-root", str(self.tmp), "publish", "--report", str(b_loc1)]), monitor.EXIT_OK)

        # Next run has truncated `San Antoni... (TX)`, generic `Insurance Company`, and omitted est
        raw_loc2 = self.tmp / "raw_loc2.json"
        raw_loc2.write_text(json.dumps({
            "schema_version": 1, "status": "ok", "search_url": "x",
            "observed_at": "2027-01-01T15:10:00Z", "counter_after": 1,
            "lots": [{
                "lot_id": "1-99200001", "vin": "WA1EAAFY6R2092001", "year": 2024, "horsepower": 261,
                "mileage_k": 20, "seller": "Insurance Company", "seller_approved": True,
                "sale_doc": "Salvage (TX)", "export_ok": True, "location": "San Antoni... (TX)",
                "damage": "Front end", "status": "Run and Drive",
                "auction_start_gmt": "2027-01-06 15:00", "current_bid_usd": 1200, "sale_status": "upcoming",
            }],
        }), encoding="utf-8")
        b_loc2 = self.tmp / "b_loc2.json"
        self.assertEqual(
            monitor.main([
                "--repo-root", str(self.tmp), "build",
                "--search", "audi-q5-2021-2024", "--raw", str(raw_loc2),
                "--write-snapshot", "--vpic-mode", "off", "--out", str(b_loc2),
            ]),
            monitor.EXIT_OK,
        )
        self.assertEqual(monitor.main(["--repo-root", str(self.tmp), "publish", "--report", str(b_loc2)]), monitor.EXIT_OK)
        l_loc2 = reg.load_all_lots(self.tmp)["1-99200001"]
        self.assertEqual(l_loc2["listing"]["location"], "San Antonio (TX)")
        self.assertEqual(l_loc2["listing"]["seller"], "Progressive Casualty Insurance")
        self.assertEqual(l_loc2["listing"]["est_min_usd"], 10000)
        self.assertEqual(l_loc2["listing"]["est_max_usd"], 14000)

        # Monotonic last_seen_at guard: replaying older observed_at MUST NOT roll back last_seen_at
        b_loc1_old = json.loads(b_loc1.read_text(encoding="utf-8"))
        b_loc1_old["observed_at"] = "2026-12-01T00:00:00Z"
        b_loc1_old["write_snapshot"] = False
        b_loc1_old_p = self.tmp / "b_loc1_old.json"
        b_loc1_old_p.write_text(json.dumps(b_loc1_old), encoding="utf-8")
        self.assertEqual(monitor.main(["--repo-root", str(self.tmp), "publish", "--report", str(b_loc1_old_p)]), monitor.EXIT_OK)
        self.assertEqual(reg.load_all_lots(self.tmp)["1-99200001"]["last_seen_at"], "2027-01-01T15:10:00Z")

        # 5) M-P1-1: excluded_cache_delta preserves raw.sale_doc on seller_no_info_clean_title
        raw_clean = self.tmp / "raw_clean_excl.json"
        raw_clean.write_text(json.dumps({
            "schema_version": 1, "status": "ok", "search_url": "x",
            "observed_at": "2027-01-01T16:00:00Z", "counter_after": 1,
            "lots": [{
                "lot_id": "1-99300001", "vin": "WA1EAAFY8R2093001", "year": 2024, "horsepower": 261,
                "mileage_k": 20, "seller": "No information", "seller_approved": None,
                "sale_doc": "Certificate of title (TX)", "export_ok": True,
                "damage": "Front end", "status": "Run and Drive", "sale_status": "upcoming",
            }],
        }), encoding="utf-8")
        det_clean = self.tmp / "det_clean_excl.tsv"
        det_clean.write_text(
            "lot_id\tseller\tseller_approved\tsecondary_damage\n"
            "1-99300001\tNo information\tyes\tNone\n",
            encoding="utf-8",
        )
        b_clean = self.tmp / "b_clean.json"
        self.assertEqual(
            monitor.main([
                "--repo-root", str(self.tmp), "build",
                "--search", "audi-q5-2021-2024", "--raw", str(raw_clean), "--details", str(det_clean),
                "--update-cache", "--vpic-mode", "off", "--out", str(b_clean),
            ]),
            monitor.EXIT_OK,
        )
        rep_clean = json.loads(b_clean.read_text(encoding="utf-8"))
        self.assertEqual(rep_clean["excluded_by_reason"].get("seller_no_info_clean_title"), 1)
        self.assertEqual(rep_clean["excluded_cache_delta"]["1-99300001"]["seller_status"], "non_insurer")
        self.assertEqual(rep_clean["excluded_cache_delta"]["1-99300001"]["sale_doc"], "Certificate of title (TX)")

        # 6) M-P1-3: partial vehicle passport (triage trim, missing engine/body/drive) backfilled on publish
        v_part = reg.create_vehicle(
            vin="WA1EAAFY0R2094001", line="audi-q5-2021-2024", make="Audi", model="Q5",
            year=2024, trim="Prestige", engine=None, body=None, drive=None,
            observed_at="2027-01-01T10:00:00Z", source="triage_visual", actor="triage",
            lot_id="1-99400001", evidence="Visual badge",
        )
        l_part = {
            "schema_version": 3, "entity": "lot", "lot_id": "1-99400001", "vin": "WA1EAAFY0R2094001",
            "line": "audi-q5-2021-2024", "platform": "Copart", "url": "https://bid.cars/en/lot/1-99400001",
            "first_seen_at": "2027-01-01T10:00:00Z", "last_seen_at": "2027-01-01T10:00:00Z", "first_snapshot": None,
            "auction_state": "upcoming", "decision": "new", "decision_reason": None, "decision_at": None,
            "v_limit_usd": None, "counteroffer_usd": None,
            "listing": {
                "mileage_k": 20, "mileage_conf": 100, "odometer_status": "Actual", "seller": "Geico",
                "seller_approved": True, "seller_status": "insurer", "sale_doc": "Salvage (OH)",
                "export_ok": True, "location": "Columbus (OH)", "damage": "Front end",
                "secondary_damage": "None", "secondary_checked": True, "vehicle_status": "Run and Drive",
                "airbags": None, "keys": None, "est_min_usd": None, "est_max_usd": None,
                "auction_start_gmt": "2027-01-06 15:00", "current_bid_usd": 0, "buy_now_usd": None,
                "open_questions": [],
            },
            "media": None, "history": None, "repair": None, "value": None,
        }
        reg.save_vehicle_card(self.tmp, v_part, [l_part])
        reg.save_lot_card(self.tmp, l_part, v_part, sibling_lots=[l_part])

        raw_part = self.tmp / "raw_part.json"
        raw_part.write_text(json.dumps({
            "schema_version": 1, "status": "ok", "search_url": "x",
            "observed_at": "2027-01-01T16:10:00Z", "counter_after": 1,
            "lots": [{
                "lot_id": "1-99400001", "vin": "WA1EAAFY0R2094001", "year": 2024, "horsepower": 261,
                "mileage_k": 20, "seller": "Geico", "seller_approved": True,
                "sale_doc": "Salvage (OH)", "export_ok": True, "location": "Columbus (OH)",
                "damage": "Front end", "secondary_damage": "None", "status": "Run and Drive",
                "auction_start_gmt": "2027-01-06 15:00", "current_bid_usd": 100, "sale_status": "upcoming",
            }],
        }), encoding="utf-8")
        b_part = self.tmp / "b_part.json"
        self.assertEqual(
            monitor.main([
                "--repo-root", str(self.tmp), "build",
                "--search", "audi-q5-2021-2024", "--raw", str(raw_part),
                "--vpic-mode", "off", "--out", str(b_part),
            ]),
            monitor.EXIT_OK,
        )
        self.assertEqual(monitor.main(["--repo-root", str(self.tmp), "publish", "--report", str(b_part)]), monitor.EXIT_OK)
        v_part_after = reg.load_all_vehicles(self.tmp)["WA1EAAFY0R2094001"]
        self.assertEqual(v_part_after["vehicle"]["trim"], "Prestige")
        self.assertEqual(v_part_after["provenance"]["trim"]["source"], "triage_visual")
        self.assertEqual(v_part_after["vehicle"]["engine"], "45 TFSI")
        self.assertEqual(v_part_after["vehicle"]["body"], "SUV")
        self.assertEqual(v_part_after["vehicle"]["drive"], "AWD")

        # 7) M-P0-2: Two-Phase Commit atomicity — cross-line VIN error leaves ZERO snapshot/cache writes on disk!
        v_q3 = reg.create_vehicle(
            vin="WA1EAAFY2R2095001", line="audi-q3-2021-2024", make="Audi", model="Q3",
            year=2024, trim="Premium Plus", engine="45 TFSI", body="SUV", drive="AWD",
            observed_at="2027-01-01T10:00:00Z", source="vin_rules_high", actor="monitor",
        )
        reg.save_vehicle_card(self.tmp, v_q3, [])
        snap_before = sorted(p.name for p in (self.tmp / "snapshots" / "audi-q5-2021-2024").glob("*.csv"))
        runs_before = (self.tmp / "state" / "monitor_runs.json").read_text(encoding="utf-8")
        bad_atom_rep = json.loads(b_part.read_text(encoding="utf-8"))
        bad_atom_rep["write_snapshot"] = True
        bad_atom_rep["skip_unchanged"] = False
        bad_atom_rep["timestamp"] = "2027-01-01T1999Z"
        bad_atom_rep["snapshot_path"] = "snapshots/audi-q5-2021-2024/2027-01-01T1955Z.csv"
        bad_atom_rep["observed_at"] = "2027-01-01T19:55:00Z"
        bad_atom_rep["passing"][0]["vin"] = "WA1EAAFY2R2095001"
        bad_atom_rep["passing"][0]["lot_id"] = "1-99500001"
        bad_atom_p = self.tmp / "bad_atom.json"
        bad_atom_p.write_text(json.dumps(bad_atom_rep), encoding="utf-8")
        self.assertEqual(monitor.main(["--repo-root", str(self.tmp), "publish", "--report", str(bad_atom_p)]), monitor.EXIT_ERROR)
        self.assertEqual(
            sorted(p.name for p in (self.tmp / "snapshots" / "audi-q5-2021-2024").glob("*.csv")),
            snap_before,
        )
        self.assertEqual((self.tmp / "state" / "monitor_runs.json").read_text(encoding="utf-8"), runs_before)
        self.assertNotIn("1-99500001", reg.load_all_lots(self.tmp))

        # Invalid --timestamp in build rejected cleanly with EXIT_ERROR
        self.assertEqual(
            monitor.main([
                "--repo-root", str(self.tmp), "build",
                "--search", "audi-q5-2021-2024", "--raw", str(raw_part),
                "--timestamp", "../bad", "--vpic-mode", "off",
            ]),
            monitor.EXIT_ERROR,
        )

        # 8) M-P1-7: plan --out + build --plan reuses vpic_cache_delta with ZERO duplicate NHTSA HTTP calls!
        raw_vpic_ov = self.tmp / "raw_vpic_ov.json"
        raw_vpic_ov.write_text(json.dumps({
            "schema_version": 1, "status": "ok", "search_url": "x",
            "observed_at": "2027-01-01T17:00:00Z", "counter_after": 1,
            "lots": [{
                "lot_id": "1-99600001", "vin": "WA1ZZAFY9R2096001", "year": 2024, "horsepower": 261,
                "mileage_k": 15, "seller": "Geico", "seller_approved": True,
                "sale_doc": "Salvage (OH)", "export_ok": True, "location": "Columbus (OH)",
                "damage": "Front end", "secondary_damage": "None", "status": "Run and Drive",
                "auction_start_gmt": "2027-01-06 15:00", "current_bid_usd": 500, "sale_status": "upcoming",
            }],
        }), encoding="utf-8")
        fake_vpic = [{
            "ErrorCode": "0", "Make": "AUDI", "Model": "Q5", "ModelYear": "2024",
            "Series": "SUV", "Series2": "", "Trim": "quattro Prestige", "Trim2": "",
            "BodyClass": "Sport Utility Vehicle (SUV)/Multi-Purpose Vehicle (MPV)",
            "DriveType": "AWD/All-Wheel Drive", "EngineHP": "261",
            "FuelTypePrimary": "Gasoline", "FuelTypeSecondary": "", "ElectrificationLevel": "",
        }]
        plan_ov = self.tmp / "plan_ov.json"
        build_ov = self.tmp / "build_ov.json"
        with mock.patch.object(monitor.vin_validator, "fetch_vpic_batch", return_value=fake_vpic) as m_fetch:
            self.assertEqual(
                monitor.main([
                    "--repo-root", str(self.tmp), "plan",
                    "--search", "audi-q5-2021-2024", "--raw", str(raw_vpic_ov),
                    "--vpic-mode", "auto", "--out", str(plan_ov),
                ]),
                monitor.EXIT_OK,
            )
            self.assertEqual(m_fetch.call_count, 1)
            self.assertEqual(
                monitor.main([
                    "--repo-root", str(self.tmp), "build",
                    "--search", "audi-q5-2021-2024", "--raw", str(raw_vpic_ov),
                    "--plan", str(plan_ov), "--vpic-mode", "auto", "--out", str(build_ov),
                ]),
                monitor.EXIT_OK,
            )
            # Build reused plan's vpic_cache_delta -> ZERO second HTTP call!
            self.assertEqual(m_fetch.call_count, 1)
        b_ov_data = json.loads(build_ov.read_text(encoding="utf-8"))
        self.assertEqual(b_ov_data["vpic_cache_hits"], 1)
        self.assertEqual(b_ov_data["vpic_fetched_count"], 0)
        self.assertIn("WA1ZZAFY:2024", b_ov_data["vpic_cache_delta"])

        # 9) M-P0-1 end-to-end MONITOR -> BOARD: syncing excluded existing lot moves it to hidden_out_of_criteria
        #    and monitor.py audit catches stale excluded_lots <-> registry/lots drift!
        l_stale_ex = reg.load_all_lots(self.tmp)["1-99400001"]
        l_stale_ex["listing"]["seller"] = "Non-insurance Company"
        l_stale_ex["listing"]["seller_approved"] = None
        l_stale_ex["listing"]["seller_status"] = "unverified"
        reg.save_lot_card(self.tmp, l_stale_ex, reg.load_all_vehicles(self.tmp)["WA1EAAFY0R2094001"])
        excl_p = self.tmp / "state" / "excluded_lots.json"
        excl_obj = monitor.load_excluded_lots_cache(excl_p)
        excl_obj.setdefault("lots", {})["1-99400001"] = {
            "vin": "WA1EAAFY0R2094001", "seller": "Non-insurance Company",
            "seller_approved": False, "seller_status": "non_insurer",
            "sale_doc": "Salvage (OH)", "export_ok": True,
            "loss_type": "Collision", "secondary_damage": "None",
            "secondary_checked": True, "checked_at": "2027-01-01T18:00:00Z",
        }
        monitor.save_excluded_lots_cache(excl_p, excl_obj)
        # monitor.py audit MUST catch this stale overlap!
        self.assertEqual(monitor.main(["--repo-root", str(self.tmp), "audit", "--offline"]), monitor.EXIT_AUDIT_FAIL)
        # Running build+publish with listing showing `---` / `?` uses excluded_lots.json (`non_insurer`),
        # syncs non_insurer back to registry/lots/, and BOARD hides it in hidden_out_of_criteria!
        raw_sync_ex = self.tmp / "raw_sync_ex.json"
        raw_sync_ex.write_text(json.dumps({
            "schema_version": 1, "status": "ok", "search_url": "x",
            "observed_at": "2027-01-01T18:10:00Z", "counter_after": 1,
            "lots": [{
                "lot_id": "1-99400001", "vin": "WA1EAAFY0R2094001", "year": 2024, "horsepower": 261,
                "mileage_k": 20, "seller": "---", "seller_approved": None,
                "sale_doc": "Salvage (OH)", "export_ok": True, "location": "Columbus (OH)",
                "damage": "Front end", "secondary_damage": "None", "status": "Run and Drive",
                "auction_start_gmt": "2027-01-06 15:00", "current_bid_usd": 100, "sale_status": "upcoming",
            }],
        }), encoding="utf-8")
        b_sync = self.tmp / "b_sync_ex.json"
        self.assertEqual(
            monitor.main([
                "--repo-root", str(self.tmp), "build",
                "--search", "audi-q5-2021-2024", "--raw", str(raw_sync_ex),
                "--vpic-mode", "off", "--out", str(b_sync),
            ]),
            monitor.EXIT_OK,
        )
        self.assertEqual(monitor.main(["--repo-root", str(self.tmp), "publish", "--report", str(b_sync)]), monitor.EXIT_OK)
        b_json = board.build_board_json(self.tmp)
        b_by_id = {x["lot_id"]: x for x in b_json["lots"]}
        self.assertEqual(b_by_id["1-99400001"]["board_bucket"], "hidden_out_of_criteria")
        # Fix fixture legacy snapshot sort so monitor audit runs cleanly now
        prev_csv = self.tmp / "snapshots" / "audi-q5-2021-2024" / "2026-12-22T0706Z.csv"
        lines_prev = prev_csv.read_text(encoding="utf-8").splitlines()
        prev_csv.write_text("\n".join([lines_prev[0]] + sorted(lines_prev[1:])) + "\n", encoding="utf-8", newline="\n")
        self.assertEqual(monitor.main(["--repo-root", str(self.tmp), "audit", "--offline"]), monitor.EXIT_OK)

        # 10) M-P2-6: git_sync.py publish --from-report with empty modified_files -> clean no-op (exit 0, committed=False)
        empty_pub = self.tmp / "empty_pub.json"
        empty_pub.write_text(json.dumps({"modified_files": [], "commit_subject": "No-op"}), encoding="utf-8")
        # Only test git_sync empty report handling via a tiny local git repo
        import subprocess
        git_tmp = self.tmp / "git_noop_repo"
        git_tmp.mkdir()
        subprocess.run(["git", "init", "-b", "main"], cwd=str(git_tmp), check=True, capture_output=True)
        subprocess.run(["git", "config", "user.email", "t@e.com"], cwd=str(git_tmp), check=True, capture_output=True)
        subprocess.run(["git", "config", "user.name", "Test"], cwd=str(git_tmp), check=True, capture_output=True)
        (git_tmp / "README.md").write_text("hi\n", encoding="utf-8")
        subprocess.run(["git", "add", "README.md"], cwd=str(git_tmp), check=True, capture_output=True)
        subprocess.run(["git", "commit", "-m", "init"], cwd=str(git_tmp), check=True, capture_output=True)
        buf_gs = io.StringIO()
        with contextlib.redirect_stdout(buf_gs):
            rc_gs = git_sync.main([
                "--repo-root", str(git_tmp), "publish",
                "--zone", "core", "--from-report", str(empty_pub), "--no-push",
            ])
        self.assertEqual(rc_gs, git_sync.EXIT_OK)
        self.assertFalse(json.loads(buf_gs.getvalue())["committed"])


class TestMonitorReviewFixesHandoff(unittest.TestCase):
    """Exact regression tests for handoffs/to-core/2027-01-01-monitor-review-fixes.md (items 1-5)."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="auctioneer-review-fixes-"))
        shutil.copytree(REPO_ROOT / "rules", self.tmp / "rules")
        shutil.copytree(REPO_ROOT / "searches", self.tmp / "searches")
        (self.tmp / "snapshots" / "audi-q5-2021-2024").mkdir(parents=True)
        (self.tmp / ".github").mkdir(parents=True, exist_ok=True)
        shutil.copy2(REPO_ROOT / ".github" / "ownership.json", self.tmp / ".github" / "ownership.json")

        # Seed 8 verified audi-q5-2021-2024 lots (including 0-45418708 with Geico Insurance & $15,500 bid)
        self.seeded: list[tuple[str, str, str, int]] = [
            ("0-45418708", "WA1EAAFY0R2054101", "Geico Insurance", 15500),
            ("0-45418709", "WA1EAAFY2R2054102", "Progressive Casualty Insurance", 3200),
            ("0-45418710", "WA1EAAFY4R2054103", "State Farm Group Insurance", 4100),
            ("0-45418711", "WA1EAAFY6R2054104", "Allstate Insurance", 2500),
            ("0-45418712", "WA1EAAFY8R2054105", "USAA", 5100),
            ("0-45418713", "WA1EAAFYXR2054106", "Farmers Insurance", 1800),
            ("0-45418714", "WA1EAAFY1R2054107", "Liberty Mutual", 2900),
            ("0-45418715", "WA1EAAFY3R2054108", "Travelers Insurance", 6200),
        ]
        for lid, vin, seller, bid in self.seeded:
            v = reg.create_vehicle(
                vin=vin, line="audi-q5-2021-2024", make="Audi", model="Q5",
                year=2024, trim="Premium Plus", engine="45 TFSI", body="SUV", drive="AWD",
                observed_at="2027-01-01T10:00:00Z", source="vin_rules_high", actor="monitor", lot_id=lid,
            )
            l = {
                "schema_version": 3, "entity": "lot", "lot_id": lid, "vin": vin, "line": "audi-q5-2021-2024",
                "platform": "IAAI", "url": f"https://bid.cars/en/lot/{lid}/v0",
                "first_seen_at": "2027-01-01T10:00:00Z", "last_seen_at": "2027-01-01T10:00:00Z",
                "first_snapshot": None, "auction_state": "upcoming", "decision": "new",
                "decision_reason": None, "decision_at": None, "v_limit_usd": None, "counteroffer_usd": None,
                "listing": {
                    "mileage_k": 20, "mileage_conf": 100, "odometer_status": "Actual",
                    "seller": seller, "seller_approved": True, "seller_status": "insurer",
                    "sale_doc": "Salvage (OH)", "export_ok": True, "location": "Columbus (OH)",
                    "damage": "Front end", "secondary_damage": "None", "secondary_checked": True,
                    "vehicle_status": "Run and Drive", "airbags": "Intact", "keys": "Present",
                    "est_min_usd": 10000, "est_max_usd": 14000,
                    "auction_start_gmt": "2027-01-05 14:30", "current_bid_usd": bid, "buy_now_usd": None,
                    "open_questions": [],
                },
                "media": None, "history": None, "repair": None, "value": None,
            }
            reg.save_vehicle_card(self.tmp, v, [l])
            reg.save_lot_card(self.tmp, l, v, sibling_lots=[l])

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _raw_tsv_row(
        self,
        lid: str,
        vin: str,
        *,
        seller: str = "Geico Insurance",
        seller_approved: str = "yes",
        bid: str = "$1,000",
        auction_start: str = "2027-01-05 14:30 GMT",
        sale_status: str = "upcoming",
        url: str | None = None,
    ) -> str:
        eff_url = url or f"https://bid.cars/en/lot/{lid}/v0"
        return "\t".join([
            lid, vin, "2024", "261HP", "20,000 mi Actual",
            seller, seller_approved, "Salvage (OH)", "yes", "Columbus (OH)",
            "Front end", "Run and Drive", "$10,000 - $14,000",
            auction_start, bid, "", sale_status, eff_url,
        ])

    def _write_raw_tsv(self, name: str, rows: list[str], *, observed_at: str = "2027-01-02T10:00:00Z") -> Path:
        hdr = "\t".join([
            "lot_id", "vin", "year", "hp", "mileage",
            "seller", "seller_approved", "sale_doc", "export_ok", "location",
            "damage", "status", "est", "auction_start", "bid", "buy_now", "sale_status", "url",
        ])
        p = self.tmp / name
        p.write_text(
            f"# all={len(rows)} observed_at={observed_at}\n{hdr}\n" + "\n".join(rows) + "\n",
            encoding="utf-8",
            newline="\n",
        )
        return p

    def test_review_fix_1_missing_seller_name_with_explicit_seller_approved_in_details(self) -> None:
        import contextlib
        import io

        new_lid = "1-95000001"
        new_vin = "WA1EAAFY5R2095001"
        raw_p = self._write_raw_tsv("raw_f1.tsv", [
            self._raw_tsv_row("0-45418708", "WA1EAAFY0R2054101", seller="Geico Insurance", seller_approved="yes"),
            self._raw_tsv_row(new_lid, new_vin, seller="---", seller_approved="?"),
        ])

        # Case 1a: Updating / no -> exit 0, excluded as seller_not_approved
        det_no = self.tmp / "det_f1_no.tsv"
        det_no.write_text(
            "lot_id\tvin\trow_status\tseller\tseller_approved\tsecondary_damage\n"
            f"{new_lid}\t{new_vin}\tok\tUpdating\tno\tNone\n",
            encoding="utf-8",
        )
        b_no = self.tmp / "b_f1_no.json"
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = monitor.main([
                "--repo-root", str(self.tmp), "build",
                "--search", "audi-q5-2021-2024", "--raw", str(raw_p), "--details", str(det_no),
                "--update-cache", "--vpic-mode", "off", "--out", str(b_no),
            ])
        self.assertEqual(rc, monitor.EXIT_OK, buf.getvalue())
        rep_no = json.loads(b_no.read_text(encoding="utf-8"))
        self.assertEqual(rep_no["excluded_by_lot"].get(new_lid), "seller_not_approved")
        self.assertIn(new_lid, rep_no["excluded_cache_delta"])
        self.assertEqual(rep_no["excluded_cache_delta"][new_lid]["seller_status"], "non_insurer")

        # Cases 1b, 1c, 1d: Updating/yes, ---/yes, empty/yes -> exit 0, lot passes as unverified
        for tag, det_seller in (("updating_yes", "Updating"), ("dashes_yes", "---"), ("empty_yes", "")):
            with self.subTest(case=tag):
                det_p = self.tmp / f"det_f1_{tag}.tsv"
                det_p.write_text(
                    "lot_id\tvin\trow_status\tseller\tseller_approved\tsecondary_damage\n"
                    f"{new_lid}\t{new_vin}\tok\t{det_seller}\tyes\tNone\n",
                    encoding="utf-8",
                )
                b_p = self.tmp / f"b_f1_{tag}.json"
                buf_y = io.StringIO()
                with contextlib.redirect_stdout(buf_y):
                    rc_y = monitor.main([
                        "--repo-root", str(self.tmp), "build",
                        "--search", "audi-q5-2021-2024", "--raw", str(raw_p), "--details", str(det_p),
                        "--write-snapshot", "--vpic-mode", "off", "--out", str(b_p),
                    ])
                self.assertEqual(rc_y, monitor.EXIT_OK, f"{tag}: {buf_y.getvalue()}")
                rep_y = json.loads(b_p.read_text(encoding="utf-8"))
                by_id = {x["lot_id"]: x for x in rep_y["passing"]}
                self.assertIn(new_lid, by_id)
                self.assertEqual(by_id[new_lid]["seller_status"], "unverified")
                self.assertIs(by_id[new_lid]["_meta"]["seller_approved"], True)

        # Case 1f: empty seller / no -> exit 0, excluded as seller_not_approved & cached
        det_empty_no = self.tmp / "det_f1_empty_no.tsv"
        det_empty_no.write_text(
            "lot_id\tvin\trow_status\tseller\tseller_approved\tsecondary_damage\n"
            f"{new_lid}\t{new_vin}\tok\t\tno\tNone\n",
            encoding="utf-8",
        )
        b_eno = self.tmp / "b_f1_empty_no.json"
        self.assertEqual(
            monitor.main([
                "--repo-root", str(self.tmp), "build",
                "--search", "audi-q5-2021-2024", "--raw", str(raw_p), "--details", str(det_empty_no),
                "--update-cache", "--vpic-mode", "off", "--out", str(b_eno),
            ]),
            monitor.EXIT_OK,
        )
        rep_eno = json.loads(b_eno.read_text(encoding="utf-8"))
        self.assertEqual(rep_eno["excluded_by_lot"].get(new_lid), "seller_not_approved")
        self.assertIn(new_lid, rep_eno["excluded_cache_delta"])

        # Case 1e: empty/? seller_approved still fails closed with EXIT_INCOMPLETE (2)
        det_q = self.tmp / "det_f1_q.tsv"
        det_q.write_text(
            "lot_id\tvin\trow_status\tseller\tseller_approved\tsecondary_damage\n"
            f"{new_lid}\t{new_vin}\tok\tUpdating\t?\tNone\n",
            encoding="utf-8",
        )
        buf_q = io.StringIO()
        with contextlib.redirect_stdout(buf_q):
            rc_q = monitor.main([
                "--repo-root", str(self.tmp), "build",
                "--search", "audi-q5-2021-2024", "--raw", str(raw_p), "--details", str(det_q),
                "--vpic-mode", "off",
            ])
        self.assertEqual(rc_q, monitor.EXIT_INCOMPLETE)
        self.assertEqual(json.loads(buf_q.getvalue())["incomplete_seller_detail_ids"], [new_lid])

    def test_review_fix_2_raw_only_exclusion_never_mutates_existing_lot_card(self) -> None:
        import contextlib
        import io
        import board

        # Run 1: raw has seller_approved=no for existing Geico Insurance lot 0-45418708, NO --details
        raw_r1 = self._write_raw_tsv(
            "raw_f2_r1.tsv",
            [self._raw_tsv_row("0-45418708", "WA1EAAFY0R2054101", seller="Geico Insurance", seller_approved="no")],
            observed_at="2027-01-02T10:00:00Z",
        )
        b_r1 = self.tmp / "b_f2_r1.json"
        self.assertEqual(
            monitor.main([
                "--repo-root", str(self.tmp), "build",
                "--search", "audi-q5-2021-2024", "--raw", str(raw_r1),
                "--write-snapshot", "--update-cache", "--vpic-mode", "off", "--out", str(b_r1),
            ]),
            monitor.EXIT_OK,
        )
        rep_r1 = json.loads(b_r1.read_text(encoding="utf-8"))
        # Excluded from snapshot as seller_not_approved, but NOT queued for card mutation
        self.assertEqual(rep_r1["excluded_by_lot"].get("0-45418708"), "seller_not_approved")
        self.assertEqual(rep_r1["excluded_existing_updates"], {})

        self.assertEqual(
            monitor.main(["--repo-root", str(self.tmp), "publish", "--report", str(b_r1)]),
            monitor.EXIT_OK,
        )
        card_after_r1 = reg.load_all_lots(self.tmp)["0-45418708"]
        self.assertEqual(card_after_r1["listing"]["seller_status"], "insurer")
        self.assertEqual(card_after_r1["listing"]["seller"], "Geico Insurance")
        b_lots = {x["lot_id"]: x for x in board.build_board_json(self.tmp)["lots"]}
        self.assertEqual(b_lots["0-45418708"]["board_bucket"], "new")

        # Run 2: later observed_at with seller_approved=? recovers cleanly (passes without being stuck excluded)
        raw_r2 = self._write_raw_tsv(
            "raw_f2_r2.tsv",
            [self._raw_tsv_row("0-45418708", "WA1EAAFY0R2054101", seller="Geico Insurance", seller_approved="?")],
            observed_at="2027-01-03T10:00:00Z",
        )
        buf_p2 = io.StringIO()
        with contextlib.redirect_stdout(buf_p2):
            rc_p2 = monitor.main([
                "--repo-root", str(self.tmp), "plan",
                "--search", "audi-q5-2021-2024", "--raw", str(raw_r2), "--vpic-mode", "off",
            ])
        self.assertEqual(rc_p2, monitor.EXIT_OK)
        plan_r2 = json.loads(buf_p2.getvalue())
        self.assertEqual(plan_r2["candidates_count"], 1)
        self.assertEqual(plan_r2["detail_urls"], [])

        # Same guard for raw-only secondary_damage (not from --details and not in excluded_lots.json)
        l_sec = reg.load_all_lots(self.tmp)["0-45418709"]
        l_sec["listing"]["secondary_checked"] = False
        l_sec["listing"]["secondary_damage"] = None
        reg.save_lot_card(self.tmp, l_sec, reg.load_all_vehicles(self.tmp)[l_sec["vin"]])

        raw_sec = self.tmp / "raw_f2_sec.json"
        raw_sec.write_text(json.dumps({
            "schema_version": 1, "status": "ok", "search_url": "x",
            "observed_at": "2027-01-02T11:00:00Z", "counter_after": 1,
            "lots": [{
                "lot_id": "0-45418709", "vin": "WA1EAAFY2R2054102", "year": 2024, "horsepower": 261,
                "mileage_k": 20, "seller": "Progressive Casualty Insurance", "seller_approved": True,
                "sale_doc": "Salvage (OH)", "export_ok": True, "damage": "Front end",
                "secondary_damage": "Water/Flood", "status": "Run and Drive", "sale_status": "upcoming",
            }],
        }), encoding="utf-8")
        b_sec = self.tmp / "b_f2_sec.json"
        self.assertEqual(
            monitor.main([
                "--repo-root", str(self.tmp), "build",
                "--search", "audi-q5-2021-2024", "--raw", str(raw_sec),
                "--vpic-mode", "off", "--out", str(b_sec),
            ]),
            monitor.EXIT_OK,
        )
        self.assertEqual(json.loads(b_sec.read_text(encoding="utf-8"))["excluded_existing_updates"], {})

    def test_review_fix_3_publish_rolls_back_all_writes_on_oserror(self) -> None:
        from unittest import mock

        def _git(*args: str) -> str:
            return subprocess.run(
                ["git", *args], cwd=str(self.tmp), text=True, capture_output=True, check=True
            ).stdout.strip()

        _git("init", "-b", "main")
        _git("config", "user.name", "Test")
        _git("config", "user.email", "test@example.com")
        _git("add", ".")
        _git("commit", "-m", "Seed 8 lots")
        self.assertEqual(_git("status", "--short"), "")

        # Prepare build report that updates all 8 existing lots + creates 1 brand-new lot + writes snapshot & monitor_runs.json
        rows = [
            self._raw_tsv_row(lid, vin, seller=seller, bid=f"${bid + 500}")
            for lid, vin, seller, bid in self.seeded
        ]
        rows.append(self._raw_tsv_row("1-95000099", "WA1EAAFY7R2095099", seller="Geico Insurance", seller_approved="yes", bid="$900"))
        raw_p = self._write_raw_tsv("raw_f3.tsv", rows, observed_at="2027-01-02T10:00:00Z")
        det_p = self.tmp / "det_f3.tsv"
        det_p.write_text(
            "lot_id\tvin\trow_status\tsecondary_damage\n"
            "1-95000099\tWA1EAAFY7R2095099\tok\tNone\n",
            encoding="utf-8",
        )
        scratch = Path(tempfile.mkdtemp(prefix="auctioneer-f3-scratch-"))
        self.addCleanup(lambda: shutil.rmtree(scratch, ignore_errors=True))
        b_p = scratch / "build_f3.json"
        # Move temp inputs outside git repo so git status reflects only repo files
        raw_ext = scratch / "raw_f3.tsv"
        det_ext = scratch / "det_f3.tsv"
        shutil.move(str(raw_p), str(raw_ext))
        shutil.move(str(det_p), str(det_ext))
        self.assertEqual(_git("status", "--short"), "")

        self.assertEqual(
            monitor.main([
                "--repo-root", str(self.tmp), "build",
                "--search", "audi-q5-2021-2024", "--raw", str(raw_ext), "--details", str(det_ext),
                "--write-snapshot", "--vpic-mode", "off", "--out", str(b_p),
            ]),
            monitor.EXIT_OK,
        )

        orig_write_text = Path.write_text
        reg_write_count = 0

        def flaky_write_text(path_self: Path, *wargs: object, **wkwargs: object) -> int:
            nonlocal reg_write_count
            if "registry" in path_self.parts:
                reg_write_count += 1
                if reg_write_count >= 6:
                    raise OSError("Simulated failure on 6th registry write")
            return orig_write_text(path_self, *wargs, **wkwargs)

        with mock.patch.object(Path, "write_text", flaky_write_text):
            rc = monitor.main(["--repo-root", str(self.tmp), "publish", "--report", str(b_p)])

        self.assertEqual(rc, monitor.EXIT_ERROR)
        self.assertEqual(reg_write_count, 6)
        self.assertEqual(_git("status", "--short"), "", f"Dirty files left after OSError: {_git('status', '--short')}")
        self.assertFalse((self.tmp / "registry" / "lots" / "audi-q5-2021-2024" / "1-95000099.md").exists())
        self.assertFalse((self.tmp / "state" / "monitor_runs.json").exists())

    def test_review_fix_4_stale_build_report_never_rolls_back_newer_lot_card(self) -> None:
        raw_jan2 = self._write_raw_tsv(
            "raw_f4_jan2.tsv",
            [self._raw_tsv_row(
                "0-45418708", "WA1EAAFY0R2054101",
                bid="$100", sale_status="upcoming", url="https://bid.cars/en/lot/0-45418708/jan2",
            )],
            observed_at="2027-01-02T10:00:00Z",
        )
        b_jan2 = self.tmp / "b_f4_jan2.json"
        self.assertEqual(
            monitor.main([
                "--repo-root", str(self.tmp), "build",
                "--search", "audi-q5-2021-2024", "--raw", str(raw_jan2),
                "--write-snapshot", "--vpic-mode", "off", "--out", str(b_jan2),
            ]),
            monitor.EXIT_OK,
        )
        self.assertEqual(monitor.main(["--repo-root", str(self.tmp), "publish", "--report", str(b_jan2)]), monitor.EXIT_OK)
        self.assertEqual(reg.load_all_lots(self.tmp)["0-45418708"]["listing"]["current_bid_usd"], 100)

        raw_jan3 = self._write_raw_tsv(
            "raw_f4_jan3.tsv",
            [self._raw_tsv_row(
                "0-45418708", "WA1EAAFY0R2054101",
                bid="$5,000", sale_status="live", url="https://bid.cars/en/lot/0-45418708/jan3",
            )],
            observed_at="2027-01-03T10:00:00Z",
        )
        b_jan3 = self.tmp / "b_f4_jan3.json"
        self.assertEqual(
            monitor.main([
                "--repo-root", str(self.tmp), "build",
                "--search", "audi-q5-2021-2024", "--raw", str(raw_jan3),
                "--write-snapshot", "--vpic-mode", "off", "--out", str(b_jan3),
            ]),
            monitor.EXIT_OK,
        )
        self.assertEqual(monitor.main(["--repo-root", str(self.tmp), "publish", "--report", str(b_jan3)]), monitor.EXIT_OK)
        after_jan3 = reg.load_all_lots(self.tmp)["0-45418708"]
        self.assertEqual(after_jan3["listing"]["current_bid_usd"], 5000)
        self.assertEqual(after_jan3["auction_state"], "live")
        self.assertEqual(after_jan3["url"], "https://bid.cars/en/lot/0-45418708/jan3")

        # Replay Jan 2 build report: must NOT roll back listing, url, auction_state, or last_seen_at
        self.assertEqual(monitor.main(["--repo-root", str(self.tmp), "publish", "--report", str(b_jan2)]), monitor.EXIT_OK)
        after_replay = reg.load_all_lots(self.tmp)["0-45418708"]
        self.assertEqual(after_replay["last_seen_at"], "2027-01-03T10:00:00Z")
        self.assertEqual(after_replay["listing"]["current_bid_usd"], 5000)
        self.assertEqual(after_replay["url"], "https://bid.cars/en/lot/0-45418708/jan3")
        self.assertEqual(after_replay["auction_state"], "live")

    def test_review_fix_5_empty_bid_preserves_existing_bid_unless_explicit_zero_or_new_round(self) -> None:
        # 5a: Empty bid cell for same round preserves $15,500 on 0-45418708
        raw_empty = self._write_raw_tsv(
            "raw_f5_empty.tsv",
            [self._raw_tsv_row("0-45418708", "WA1EAAFY0R2054101", bid="", auction_start="2027-01-05 14:30 GMT")],
            observed_at="2027-01-02T10:00:00Z",
        )
        b_empty = self.tmp / "b_f5_empty.json"
        self.assertEqual(
            monitor.main([
                "--repo-root", str(self.tmp), "build",
                "--search", "audi-q5-2021-2024", "--raw", str(raw_empty),
                "--vpic-mode", "off", "--out", str(b_empty),
            ]),
            monitor.EXIT_OK,
        )
        self.assertEqual(monitor.main(["--repo-root", str(self.tmp), "publish", "--report", str(b_empty)]), monitor.EXIT_OK)
        self.assertEqual(reg.load_all_lots(self.tmp)["0-45418708"]["listing"]["current_bid_usd"], 15500)

        # 5b: Explicit $0 overwrites bid with 0
        raw_zero = self._write_raw_tsv(
            "raw_f5_zero.tsv",
            [self._raw_tsv_row("0-45418708", "WA1EAAFY0R2054101", bid="$0", auction_start="2027-01-05 14:30 GMT")],
            observed_at="2027-01-02T11:00:00Z",
        )
        b_zero = self.tmp / "b_f5_zero.json"
        self.assertEqual(
            monitor.main([
                "--repo-root", str(self.tmp), "build",
                "--search", "audi-q5-2021-2024", "--raw", str(raw_zero),
                "--vpic-mode", "off", "--out", str(b_zero),
            ]),
            monitor.EXIT_OK,
        )
        self.assertEqual(monitor.main(["--repo-root", str(self.tmp), "publish", "--report", str(b_zero)]), monitor.EXIT_OK)
        self.assertEqual(reg.load_all_lots(self.tmp)["0-45418708"]["listing"]["current_bid_usd"], 0)

        # 5c: New auction round with empty bid cell does NOT carry over previous round's bid ($3,200 on 0-45418709)
        raw_new_round = self._write_raw_tsv(
            "raw_f5_new_round.tsv",
            [self._raw_tsv_row("0-45418709", "WA1EAAFY2R2054102", seller="Progressive Casualty Insurance", bid="", auction_start="2027-01-12 14:30 GMT")],
            observed_at="2027-01-06T10:00:00Z",
        )
        b_nr = self.tmp / "b_f5_nr.json"
        self.assertEqual(
            monitor.main([
                "--repo-root", str(self.tmp), "build",
                "--search", "audi-q5-2021-2024", "--raw", str(raw_new_round),
                "--vpic-mode", "off", "--out", str(b_nr),
            ]),
            monitor.EXIT_OK,
        )
        self.assertEqual(monitor.main(["--repo-root", str(self.tmp), "publish", "--report", str(b_nr)]), monitor.EXIT_OK)
        self.assertIsNone(reg.load_all_lots(self.tmp)["0-45418709"]["listing"]["current_bid_usd"])

        # 5d: Brand-new lot with empty bid cell gets null (not 0); explicit $0 gets 0
        raw_new_empty = self._write_raw_tsv(
            "raw_f5_new_empty.tsv",
            [
                self._raw_tsv_row("1-95000501", "WA1EAAFY1R2095501", seller="Geico Insurance", bid=""),
                self._raw_tsv_row("1-95000502", "WA1EAAFY3R2095502", seller="Geico Insurance", bid="$0"),
            ],
            observed_at="2027-01-06T11:00:00Z",
        )
        det_new_empty = self.tmp / "det_f5_new_empty.tsv"
        det_new_empty.write_text(
            "lot_id\tvin\trow_status\tsecondary_damage\n"
            "1-95000501\tWA1EAAFY1R2095501\tok\tNone\n"
            "1-95000502\tWA1EAAFY3R2095502\tok\tNone\n",
            encoding="utf-8",
        )
        b_ne = self.tmp / "b_f5_ne.json"
        self.assertEqual(
            monitor.main([
                "--repo-root", str(self.tmp), "build",
                "--search", "audi-q5-2021-2024", "--raw", str(raw_new_empty), "--details", str(det_new_empty),
                "--vpic-mode", "off", "--out", str(b_ne),
            ]),
            monitor.EXIT_OK,
        )
        self.assertEqual(monitor.main(["--repo-root", str(self.tmp), "publish", "--report", str(b_ne)]), monitor.EXIT_OK)
        lots_ne = reg.load_all_lots(self.tmp)
        self.assertIsNone(lots_ne["1-95000501"]["listing"]["current_bid_usd"])
        self.assertEqual(lots_ne["1-95000502"]["listing"]["current_bid_usd"], 0)

    def test_parse_est_range_spaces_nbsp_and_cents(self) -> None:
        self.assertEqual(monitor_io._parse_est_range("$10,160 - $13,910"), (10160, 13910))
        self.assertEqual(monitor_io._parse_est_range("$10 160 - $13 910"), (10160, 13910))
        self.assertEqual(monitor_io._parse_est_range("$10\u00a0160 - $13\u00a0910"), (10160, 13910))
        self.assertEqual(monitor_io._parse_est_range("$800 - $1 200"), (800, 1200))
        self.assertEqual(monitor_io._parse_est_range("$10,160.50 - $13,910.00"), (10160, 13910))
        self.assertEqual(monitor_io._parse_est_range("$10,160–$13,910"), (10160, 13910))
        self.assertEqual(monitor_io._parse_est_range(""), (None, None))
        self.assertEqual(monitor_io._parse_est_range("---"), (None, None))

    def test_monitor_json_schemas_match_live_reports_and_allowed_columns(self) -> None:
        def _assert_matches_schema(obj: object, schema: dict, path: str = "$") -> None:
            expected_type = schema.get("type")
            if expected_type is not None:
                allowed = [expected_type] if isinstance(expected_type, str) else list(expected_type)
                type_ok = False
                for t in allowed:
                    if t == "null" and obj is None:
                        type_ok = True
                    elif t == "boolean" and isinstance(obj, bool):
                        type_ok = True
                    elif t == "integer" and isinstance(obj, int) and not isinstance(obj, bool):
                        type_ok = True
                    elif t == "number" and isinstance(obj, (int, float)) and not isinstance(obj, bool):
                        type_ok = True
                    elif t == "string" and isinstance(obj, str):
                        type_ok = True
                    elif t == "array" and isinstance(obj, list):
                        type_ok = True
                    elif t == "object" and isinstance(obj, dict):
                        type_ok = True
                self.assertTrue(type_ok, f"{path}: expected type {allowed}, got {type(obj).__name__} ({obj!r})")

            if "const" in schema:
                self.assertEqual(obj, schema["const"], f"{path}: expected const {schema['const']!r}")
            if "enum" in schema:
                self.assertIn(obj, schema["enum"], f"{path}: value {obj!r} not in enum {schema['enum']!r}")
            if isinstance(obj, str):
                if "minLength" in schema:
                    self.assertGreaterEqual(len(obj), schema["minLength"], f"{path}: string too short")
                if "pattern" in schema:
                    self.assertRegex(obj, schema["pattern"], f"{path}: string does not match pattern")
            if isinstance(obj, (int, float)) and not isinstance(obj, bool) and "minimum" in schema:
                self.assertGreaterEqual(obj, schema["minimum"], f"{path}: below minimum")
            if isinstance(obj, dict) and "properties" in schema:
                props = schema["properties"]
                req = set(schema.get("required") or [])
                missing = sorted(req - set(obj.keys()))
                self.assertEqual(missing, [], f"{path}: missing required keys {missing}")
                if schema.get("additionalProperties") is False:
                    extra = sorted(set(obj.keys()) - set(props.keys()))
                    self.assertEqual(extra, [], f"{path}: unexpected extra keys {extra}")
                for k, v in obj.items():
                    if k in props:
                        _assert_matches_schema(v, props[k], f"{path}.{k}")
            if isinstance(obj, list) and isinstance(schema.get("items"), dict):
                for idx, item in enumerate(obj):
                    _assert_matches_schema(item, schema["items"], f"{path}[{idx}]")

        # 1) raw_search.schema.json & raw_lot_details.schema.json <-> monitor_io allowed columns
        raw_search_schema = json.loads((REPO_ROOT / "schemas" / "raw_search.schema.json").read_text(encoding="utf-8"))
        raw_det_schema = json.loads((REPO_ROOT / "schemas" / "raw_lot_details.schema.json").read_text(encoding="utf-8"))
        self.assertEqual(
            set(raw_search_schema["properties"]["lots"]["items"]["properties"].keys()),
            monitor_io.RAW_SEARCH_ALLOWED_COLUMNS,
        )
        self.assertEqual(
            set(raw_det_schema["properties"]["lots"]["items"]["properties"].keys()) - {"status"},
            monitor_io.DETAIL_ALLOWED_COLUMNS,
        )

        # 2) Real build & publish outputs validated against monitor_build_report / monitor_publish_report schemas
        build_schema = json.loads((REPO_ROOT / "schemas" / "monitor_build_report.schema.json").read_text(encoding="utf-8"))
        pub_schema = json.loads((REPO_ROOT / "schemas" / "monitor_publish_report.schema.json").read_text(encoding="utf-8"))

        raw_p = self._write_raw_tsv(
            "raw_schema_check.tsv",
            [
                self._raw_tsv_row("0-45418708", "WA1EAAFY0R2054101", bid="$15,800"),
                self._raw_tsv_row("1-95000601", "WA1EAAFY5R2095601", seller="Geico Insurance", bid="$1,200"),
            ],
            observed_at="2027-01-02T12:00:00Z",
        )
        det_p = self.tmp / "det_schema_check.tsv"
        det_p.write_text(
            "lot_id\tvin\trow_status\tsecondary_damage\n"
            "1-95000601\tWA1EAAFY5R2095601\tok\tNone\n",
            encoding="utf-8",
        )
        build_p = self.tmp / "build_schema_check.json"
        pub_p = self.tmp / "pub_schema_check.json"

        self.assertEqual(
            monitor.main([
                "--repo-root", str(self.tmp), "build",
                "--search", "audi-q5-2021-2024", "--raw", str(raw_p), "--details", str(det_p),
                "--write-snapshot", "--update-cache", "--vpic-mode", "off", "--out", str(build_p),
            ]),
            monitor.EXIT_OK,
        )
        build_obj = json.loads(build_p.read_text(encoding="utf-8"))
        _assert_matches_schema(build_obj, build_schema, "$build")

        self.assertEqual(
            monitor.main([
                "--repo-root", str(self.tmp), "publish",
                "--report", str(build_p), "--out", str(pub_p),
            ]),
            monitor.EXIT_OK,
        )
        pub_obj = json.loads(pub_p.read_text(encoding="utf-8"))
        _assert_matches_schema(pub_obj, pub_schema, "$publish")


if __name__ == "__main__":
    unittest.main()
