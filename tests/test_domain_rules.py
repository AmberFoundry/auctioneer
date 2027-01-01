"""Unit tests for pure domain rules (`tools/domain_rules.py`) and import DAG invariants."""

from __future__ import annotations

import ast
import copy
import sys
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
TOOLS_DIR = REPO_ROOT / "tools"
sys.path.insert(0, str(TOOLS_DIR))

import domain_rules  # noqa: E402
import mini_yaml  # noqa: E402
import registry as reg  # noqa: E402


def _extract_imported_modules(py_path: Path) -> set[str]:
    tree = ast.parse(py_path.read_text(encoding="utf-8"), filename=str(py_path))
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                names.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom):
            if node.module:
                names.add(node.module.split(".")[0])
    return names


class TestImportDagInvariants(unittest.TestCase):
    def test_domain_rules_is_pure_with_zero_internal_or_io_imports(self) -> None:
        tool_modules = {p.stem for p in TOOLS_DIR.glob("*.py") if p.stem != "domain_rules"}
        imported = _extract_imported_modules(TOOLS_DIR / "domain_rules.py")
        self.assertEqual(imported & tool_modules, set(), f"domain_rules.py must not import tools/*: {imported & tool_modules}")
        forbidden_io = {"os", "pathlib", "subprocess", "urllib", "json", "csv", "shutil", "tempfile", "http", "socket"}
        self.assertEqual(imported & forbidden_io, set(), f"domain_rules.py must not import I/O modules: {imported & forbidden_io}")

    def test_git_sync_has_zero_internal_tool_imports(self) -> None:
        tool_modules = {p.stem for p in TOOLS_DIR.glob("*.py") if p.stem != "git_sync"}
        imported = _extract_imported_modules(TOOLS_DIR / "git_sync.py")
        self.assertEqual(imported & tool_modules, set(), f"git_sync.py must not import tools/*: {imported & tool_modules}")

    def test_no_tool_module_imports_monitor(self) -> None:
        for py_path in sorted(TOOLS_DIR.glob("*.py")):
            if py_path.stem == "monitor":
                continue
            imported = _extract_imported_modules(py_path)
            self.assertNotIn(
                "monitor",
                imported,
                f"{py_path.name} must not import monitor (use domain_rules / registry instead)",
            )

    def test_monitor_io_only_imports_stdlib_and_domain_rules(self) -> None:
        tool_modules = {p.stem for p in TOOLS_DIR.glob("*.py") if p.stem not in {"monitor_io", "domain_rules"}}
        imported = _extract_imported_modules(TOOLS_DIR / "monitor_io.py")
        self.assertEqual(
            imported & tool_modules,
            set(),
            f"monitor_io.py must only import stdlib + domain_rules (found tools/*: {imported & tool_modules})",
        )
        forbidden_modules = {"subprocess", "urllib", "http", "socket", "shutil", "tempfile"}
        self.assertEqual(
            imported & forbidden_modules,
            set(),
            f"monitor_io.py must not import network/process modules: {imported & forbidden_modules}",
        )

    def test_only_monitor_imports_monitor_io(self) -> None:
        for py_path in sorted(TOOLS_DIR.glob("*.py")):
            if py_path.stem in {"monitor", "monitor_io"}:
                continue
            imported = _extract_imported_modules(py_path)
            self.assertNotIn(
                "monitor_io",
                imported,
                f"{py_path.name} must not import monitor_io (internal to MONITOR)",
            )

    def test_no_tool_module_imports_thumbs(self) -> None:
        for py_path in sorted(TOOLS_DIR.glob("*.py")):
            if py_path.stem == "thumbs":
                continue
            imported = _extract_imported_modules(py_path)
            self.assertNotIn(
                "thumbs",
                imported,
                f"{py_path.name} must not import thumbs (use media_sources / registry instead)",
            )

    def test_media_sources_only_imports_stdlib_and_registry_without_subprocess(self) -> None:
        tool_modules = {p.stem for p in TOOLS_DIR.glob("*.py") if p.stem not in {"media_sources", "registry"}}
        imported = _extract_imported_modules(TOOLS_DIR / "media_sources.py")
        self.assertEqual(
            imported & tool_modules,
            set(),
            f"media_sources.py must only import stdlib + registry (found tools/*: {imported & tool_modules})",
        )
        self.assertNotIn("subprocess", imported, "media_sources.py must not import subprocess")

    def test_thumbs_imports_only_public_registry_and_media_sources(self) -> None:
        thumbs_path = TOOLS_DIR / "thumbs.py"
        tree = ast.parse(thumbs_path.read_text(encoding="utf-8"), filename=str(thumbs_path))
        tool_modules = {p.stem for p in TOOLS_DIR.glob("*.py") if p.stem not in {"thumbs", "registry", "media_sources"}}
        imported = _extract_imported_modules(thumbs_path)
        self.assertEqual(
            imported & tool_modules,
            set(),
            f"thumbs.py must only import stdlib + registry + media_sources (found tools/*: {imported & tool_modules})",
        )
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id == "reg":
                self.assertFalse(
                    node.attr.startswith("_"),
                    f"tools/thumbs.py must not call private registry attribute `reg.{node.attr}`",
                )
                self.assertNotIn(
                    node.attr,
                    ("load_searches", "evaluate_lot_against_search", "load_scoring_config"),
                    f"tools/thumbs.py must not depend on search/scoring config `{node.attr}`",
                )


class TestPureDomainRules(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.common = mini_yaml.load_yaml_file(REPO_ROOT / "rules" / "common.yaml")
        cls.q5_search = mini_yaml.load_yaml_file(REPO_ROOT / "searches" / "audi-q5-2021-2024.yaml")
        cls.q5_rules = mini_yaml.load_yaml_file(REPO_ROOT / "rules" / "audi-q5-2021-2024.yaml")
        cls.tig21_search = mini_yaml.load_yaml_file(REPO_ROOT / "searches" / "vw-tiguan-2021-2021.yaml")
        cls.tig21_rules = mini_yaml.load_yaml_file(REPO_ROOT / "rules" / "vw-tiguan-2021-2021.yaml")

    def test_decode_vin_valid_invalid_low_conf_note_iso3779_and_hp(self) -> None:
        # Invalid VIN
        d_bad = domain_rules.decode_vin("SHORT123", self.q5_rules)
        self.assertFalse(d_bad["valid"])
        self.assertTrue(d_bad["unknown_vin"])
        self.assertEqual(d_bad["decode_source"], "invalid")
        self.assertIsNone(d_bad["rule_note_warning"])

        # Known high-confidence VIN + matching HP
        d_ok = domain_rules.decode_vin("WA1EAAFY0R2054190", self.q5_rules, horsepower=261)
        self.assertTrue(d_ok["valid"])
        self.assertEqual(d_ok["trim"], "Premium Plus")
        self.assertEqual(d_ok["engine"], "45 TFSI")
        self.assertEqual(d_ok["formatted_trim"], "Premium Plus 45 TFSI")
        self.assertEqual(d_ok["year_from_vin"], 2024)
        self.assertFalse(d_ok["unknown_vin"])
        self.assertFalse(d_ok["vin_power_mismatch"])

        # HP conflict flagged
        d_hp = domain_rules.decode_vin("WA1EAAFY0R2054190", self.q5_rules, horsepower=201)
        self.assertTrue(d_hp["vin_power_mismatch"])
        self.assertTrue(any("Конфликт VIN и мощности выдачи" in w for w in d_hp["warnings"]))

        # Low-confidence rule with custom note preserves `rule_note_warning`
        d_t21 = domain_rules.decode_vin("3VV2B7AX0MM000001", self.tig21_rules, horsepower=184)
        self.assertTrue(d_t21["valid"])
        self.assertTrue(d_t21["unknown_vin"])
        self.assertTrue(d_t21["has_possible_trims"])
        self.assertIsNotNone(d_t21["rule_note_warning"])
        self.assertIn(d_t21["rule_note_warning"], d_t21["warnings"])

        # ISO 3779 fallback year (MY2020 = 'L', MY2025 = 'S')
        self.assertEqual(domain_rules.decode_vin("WA1BAAFY5L2000101", self.q5_rules)["year_from_vin"], 2020)
        self.assertEqual(domain_rules.decode_vin("WA1BAAFY5S2000102", self.q5_rules)["year_from_vin"], 2025)

        # Missing rule code fills engine from horsepower map
        d_miss = domain_rules.decode_vin("WA1ZZAFY5R2000103", self.q5_rules, horsepower=261)
        self.assertTrue(d_miss["valid"])
        self.assertFalse(d_miss["rule_matched"])
        self.assertTrue(d_miss["unknown_vin"])
        self.assertEqual(d_miss["engine"], "45 TFSI")

    def test_classify_sale_doc_and_jurisdiction_stripping(self) -> None:
        self.assertEqual(domain_rules._strip_jurisdiction_suffix("SC (California)"), "SC")
        self.assertEqual(domain_rules._strip_jurisdiction_suffix("CT (OH)"), "CT")
        self.assertEqual(domain_rules._strip_jurisdiction_suffix("CT (Newfoundland and Labrador)"), "CT")
        self.assertEqual(domain_rules._strip_jurisdiction_suffix("Clear (Parts Only)"), "Clear (Parts Only)")

        self.assertEqual(domain_rules.classify_sale_doc("Salvage (OH)", self.common), "salvage")
        self.assertEqual(domain_rules.classify_sale_doc("SC (California)", self.common), "salvage")
        self.assertEqual(domain_rules.classify_sale_doc("CT (Arizona)", self.common), "clean")
        self.assertEqual(domain_rules.classify_sale_doc("Clear (Parts Only) (CA)", self.common), "parts_only")
        self.assertEqual(domain_rules.classify_sale_doc("CT (Unknown Status)", self.common), "unverified")
        self.assertEqual(domain_rules.classify_sale_doc("---", self.common), "unverified")
        self.assertEqual(domain_rules.classify_sale_doc(None, self.common), "unverified")

    def test_damage_exclusions_single_and_all_reasons(self) -> None:
        excl, reason = domain_rules.check_damage_exclusions("Collision", "Front end", "Water/Flood", self.common, self.q5_search)
        self.assertTrue(excl)
        self.assertEqual(reason, "damage_secondary:water")

        all_reasons = domain_rules.find_damage_exclusions("Rollover", "Fire damage", "Flood", self.common, self.q5_search)
        self.assertEqual(all_reasons, ["damage_loss:rollover", "damage_primary:fire", "damage_secondary:flood"])

        ok_excl, ok_reason = domain_rules.check_damage_exclusions("Collision", "Front end", "Rear", self.common, self.q5_search)
        self.assertFalse(ok_excl)
        self.assertIsNone(ok_reason)

    def test_evaluate_vehicle_criteria_all_bounds_and_unknown_guards(self) -> None:
        scfg = copy.deepcopy(self.q5_search)
        scfg["site"]["odometer_mi"] = [10000, 75000]
        scfg["site"]["drive"] = "AWD"
        scfg["engine"] = {"include": ["45 TFSI", "55 TFSI e"], "exclude": ["40 TFSI"]}
        scfg["trims"] = {"include": ["Premium Plus", "Prestige"], "exclude": ["S"]}

        # Passing vehicle
        ok_veh = {"trim": "Premium Plus", "engine": "45 TFSI", "body": "SUV", "drive": "AWD"}
        self.assertEqual(domain_rules.evaluate_vehicle_criteria(ok_veh, scfg, year=2024, mileage_k=10), [])
        self.assertEqual(domain_rules.evaluate_vehicle_criteria(ok_veh, scfg, year=2021, mileage_k=75), [])
        self.assertIsNone(domain_rules.check_search_vehicle_filters(ok_veh, scfg, 2024, 30))

        # Unknown drive / engine / trim / body are ignored (not falsely excluded)
        unk_veh = {"trim": "unknown", "engine": "unknown", "body": "unknown", "drive": "unknown"}
        self.assertEqual(domain_rules.evaluate_vehicle_criteria(unk_veh, scfg, year=2023, mileage_k=25), [])

        # Min odometer bound
        self.assertEqual(
            domain_rules.evaluate_vehicle_criteria(ok_veh, scfg, year=2023, mileage_k=5),
            ["mileage_under_min:5k"],
        )
        self.assertEqual(
            domain_rules.check_search_vehicle_filters(ok_veh, scfg, 2023, 5),
            "mileage_under_min:5k",
        )

        # Max odometer bound
        self.assertEqual(
            domain_rules.evaluate_vehicle_criteria(ok_veh, scfg, year=2023, mileage_k=76),
            ["mileage_over_max:76k"],
        )

        # Multiple simultaneous violations returned in deterministic order
        bad_veh = {"trim": "Premium", "engine": "40 TFSI", "body": "Sportback", "drive": "FWD"}
        reasons = domain_rules.evaluate_vehicle_criteria(bad_veh, scfg, year=2020, mileage_k=80)
        self.assertEqual(
            reasons,
            [
                "year_out_of_range:2020",
                "mileage_over_max:80k",
                "body_excluded:Sportback",
                "drive_excluded:FWD",
                "engine_excluded:40 TFSI",
                "trim_not_included:Premium",
            ],
        )
        self.assertEqual(
            domain_rules.check_search_vehicle_filters(bad_veh, scfg, 2020, 80),
            "year_out_of_range:2020",
        )

        # Engine not included (when not in exclude) and trim excluded
        bad_veh2 = {"trim": "S", "engine": "3.0 TFSI", "body": "SUV", "drive": "AWD"}
        self.assertEqual(
            domain_rules.evaluate_vehicle_criteria(bad_veh2, scfg, year=2023, mileage_k=20),
            ["engine_not_included:3.0 TFSI", "trim_excluded:S"],
        )

    def test_registry_evaluate_lot_against_search_uses_shared_criteria_and_checks(self) -> None:
        scfg = copy.deepcopy(self.q5_search)
        scfg["site"]["odometer_mi"] = [10000, 75000]

        veh = {
            "line": "audi-q5-2021-2024",
            "vehicle": {"year": 2024, "trim": "Premium Plus", "engine": "45 TFSI", "body": "SUV", "drive": "AWD"},
        }
        lot_low_mi = {
            "listing": {
                "mileage_k": 5,
                "damage": "Front end",
                "secondary_damage": "Water/Flood",
                "seller_status": "non_insurer",
            }
        }
        ok, reasons = reg.evaluate_lot_against_search(veh, lot_low_mi, scfg, self.common)
        self.assertFalse(ok)
        self.assertEqual(
            reasons,
            ["mileage_under_min:5k", "damage_secondary:water", "seller_non_insurer"],
        )

        # Line mismatch short-circuits identically to before
        veh_wrong_line = {**veh, "line": "audi-q3-2021-2024"}
        ok_m, reas_m = reg.evaluate_lot_against_search(veh_wrong_line, lot_low_mi, scfg, self.common)
        self.assertFalse(ok_m)
        self.assertEqual(reas_m, ["line_mismatch:audi-q3-2021-2024"])

    def test_resolve_vin_rule_entry_year_overrides_and_transmission_filter(self) -> None:
        m3_search = mini_yaml.load_yaml_file(REPO_ROOT / "searches" / "mazda-3-2021-2024.yaml")
        m3_rules = mini_yaml.load_yaml_file(REPO_ROOT / "rules" / "mazda-3-2021-2024.yaml")

        # AMM 2023/2024 and BMM 2024 -> transmission: Manual -> excluded by site.transmission: Automatic
        for vin, yr in (
            ("JM1BPAMM0P1000001", 2023),
            ("JM1BPAMM0R1000001", 2024),
            ("JM1BPBMM0R1000001", 2024),
        ):
            d = domain_rules.decode_vin(vin, m3_rules, horsepower=191 if yr == 2024 else 186)
            self.assertEqual(d["transmission"], "Manual", vin)
            self.assertEqual(
                domain_rules.evaluate_vehicle_criteria(d, m3_search, year=yr, mileage_k=25),
                ["transmission_excluded:Manual"],
                vin,
            )

        # BMM 2023 -> Automatic -> passes; AMM 2021 & AML 2022 -> passes (manual check via photos)
        d_bmm23 = domain_rules.decode_vin("JM1BPBMM0P1000001", m3_rules, horsepower=186)
        self.assertEqual(d_bmm23["transmission"], "Automatic")
        self.assertEqual(domain_rules.evaluate_vehicle_criteria(d_bmm23, m3_search, year=2023, mileage_k=25), [])

        d_amm21 = domain_rules.decode_vin("JM1BPAMM0M1000001", m3_rules, horsepower=186)
        self.assertIsNone(d_amm21["transmission"])
        self.assertEqual(domain_rules.evaluate_vehicle_criteria(d_amm21, m3_search, year=2021, mileage_k=25), [])

        # Year-specific possible_trims on pos7=L (ALL 2022, ALM 2023, BLM 2023/2024 only)
        self.assertEqual(
            domain_rules.resolve_vin_rule_entry(m3_rules, "ALL", 2022).get("possible_trims"),
            ["Preferred", "Carbon Edition"],
        )
        self.assertIsNone(domain_rules.resolve_vin_rule_entry(m3_rules, "ALL", 2021).get("possible_trims"))
        self.assertIsNone(domain_rules.resolve_vin_rule_entry(m3_rules, "BLL", 2022).get("possible_trims"))
        self.assertIsNone(domain_rules.resolve_vin_rule_entry(m3_rules, "ALM", 2024).get("possible_trims"))
        self.assertEqual(
            domain_rules.resolve_vin_rule_entry(m3_rules, "BLM", 2024).get("possible_trims"),
            ["Preferred", "Carbon Edition"],
        )


if __name__ == "__main__":
    unittest.main()
