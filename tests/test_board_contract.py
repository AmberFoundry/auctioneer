"""Contract tests guarding the boundary between `core` (Gemini) and `board` (Claude).

Zone: `board` (Claude). Executed both in `.github/workflows/ci.yml` and as a blocking
pre-deploy gate in `.github/workflows/pages.yml` before publishing GitHub Pages.
"""

from __future__ import annotations

import ast
import json
import re
import sys
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
TOOLS_DIR = REPO_ROOT / "tools"
DOCS_DIR = REPO_ROOT / "docs"
sys.path.insert(0, str(TOOLS_DIR))

import board  # noqa: E402
import registry as reg  # noqa: E402

# Поля карточек, которые читают tools/board.py и docs/*.js. board.py отдаёт null, если поля нет, поэтому
# переименование в Core без этой проверки прошло бы незамеченным: сайт просто потерял бы данные.
LOT_FIELDS_READ = (
    "lot_id", "vin", "line", "platform", "url", "first_seen_at", "last_seen_at",
    "auction_state", "decision", "decision_reason", "decision_at", "v_limit_usd", "counteroffer_usd",
    "listing", "listing.mileage_k", "listing.mileage_conf", "listing.damage", "listing.secondary_damage",
    "listing.secondary_checked", "listing.vehicle_status", "listing.keys", "listing.airbags",
    "listing.est_min_usd", "listing.est_max_usd", "listing.seller", "listing.seller_status", "listing.sale_doc",
    "listing.export_ok", "listing.location", "listing.auction_start_gmt", "listing.current_bid_usd", "listing.buy_now_usd",
    "media", "media.thumb_url", "media.thumb_fallback_url",
    "history", "history.iaai_item_id", "history.last_checked_at", "history.last_known_seller_reserve",
    "history.rounds", "history.sources", "history.sources[].id", "history.sources[].name", "history.sources[].url",
    "history.unresolved_conflicts", "history.current_resolved", "history.seller_reserve_usd", "history.sale_type",
    "repair", "value",
)
VEHICLE_FIELDS_READ = (
    "vin", "line", "provenance", "external_history_rounds",
    "vehicle.make", "vehicle.model", "vehicle.year", "vehicle.manufacture_year", "vehicle.trim", "vehicle.engine",
    "vehicle.body", "vehicle.drive", "vehicle.confirmed_packages", "vehicle.window_sticker_source",
)


def _schema_paths(node: dict, root: dict, prefix: str = "") -> set[str]:
    """Return every property path a JSON schema declares, e.g. `listing.keys` or `history.sources[].id`."""
    if "$ref" in node:
        target = root
        for part in node["$ref"].lstrip("#/").split("/"):
            target = target[part]
        node = target
    paths: set[str] = set()
    for combinator in ("anyOf", "oneOf", "allOf"):
        for option in node.get(combinator, []):
            paths |= _schema_paths(option, root, prefix)
    for name, child in node.get("properties", {}).items():
        path = f"{prefix}.{name}" if prefix else name
        paths |= {path} | _schema_paths(child, root, path)
    if isinstance(node.get("items"), dict):
        paths |= _schema_paths(node["items"], root, f"{prefix}[]")
    return paths


def _extract_csp_img_hosts(html_path: Path) -> set[str]:
    text = html_path.read_text(encoding="utf-8")
    m_csp = re.search(r'http-equiv="Content-Security-Policy"\s+content="([^"]+)"', text)
    if not m_csp:
        raise AssertionError(f"Missing Content-Security-Policy meta tag in {html_path.name}")
    m_img = re.search(r"img-src\s+([^;]+)", m_csp.group(1))
    if not m_img:
        raise AssertionError(f"Missing img-src directive in CSP of {html_path.name}")
    hosts: set[str] = set()
    for tok in m_img.group(1).split():
        if tok.startswith("https://"):
            hosts.add(tok.removeprefix("https://").rstrip("/").lower())
    return hosts


def _extract_js_set_strings(js_text: str, var_name: str) -> set[str]:
    m = re.search(rf"const\s+{re.escape(var_name)}\s*=\s*new\s+Set\(\[([^\]]+)\]\)", js_text)
    if not m:
        raise AssertionError(f"Could not find `const {var_name} = new Set([...])` in docs/common.js")
    return {s.lower() for s in re.findall(r"['\"]([^'\"]+)['\"]", m.group(1))}


def _extract_js_names_call(js_text: str, var_name: str) -> set[str]:
    m = re.search(rf"export\s+const\s+{re.escape(var_name)}\s*=\s*names\(([^)]+)\)", js_text)
    if not m:
        raise AssertionError(f"Could not find `export const {var_name} = names(...)` in docs/common.js")
    return set(re.findall(r"['\"]([^'\"]+)['\"]", m.group(1)))


class TestBoardCoreContract(unittest.TestCase):
    """Cross-zone contract assertions between `core` and `board`."""

    def test_board_imports_only_public_registry_api_and_no_forbidden_modules(self) -> None:
        board_path = TOOLS_DIR / "board.py"
        tree = ast.parse(board_path.read_text(encoding="utf-8"), filename=str(board_path))

        imported_mods: set[str] = set()
        reg_aliases: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top = alias.name.split(".")[0]
                    imported_mods.add(top)
                    if top == "registry":
                        reg_aliases.add(alias.asname or "registry")
            elif isinstance(node, ast.ImportFrom) and node.module:
                top = node.module.split(".")[0]
                imported_mods.add(top)
                if top == "registry":
                    for alias in node.names:
                        self.assertFalse(
                            alias.name.startswith("_"),
                            f"tools/board.py must not import private registry symbol `{alias.name}`",
                        )

        forbidden = {"subprocess", "monitor", "history", "scoring", "triage", "thumbs", "git_sync"}
        self.assertEqual(
            imported_mods & forbidden,
            set(),
            f"tools/board.py imports forbidden module(s): {sorted(imported_mods & forbidden)}",
        )
        self.assertIn("registry", imported_mods)

        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id in reg_aliases:
                self.assertFalse(
                    node.attr.startswith("_"),
                    f"tools/board.py must not call private registry attribute `{node.value.id}.{node.attr}`",
                )

    def test_core_card_loaders_expose_public_metadata_keys_path_and_notes(self) -> None:
        self.assertEqual(tuple(reg.CARD_METADATA_KEYS), ("_path", "_notes"))

        vehicles = reg.load_all_vehicles(REPO_ROOT)
        lots = reg.load_all_lots(REPO_ROOT)
        self.assertGreater(len(vehicles), 0, "Expected at least one vehicle in live registry")
        self.assertGreater(len(lots), 0, "Expected at least one lot in live registry")

        sample_v = next(iter(vehicles.values()))
        self.assertIn("_path", sample_v)
        self.assertIn("_notes", sample_v)
        self.assertIsInstance(sample_v["_path"], str)
        self.assertTrue(sample_v["_path"].startswith("registry/vehicles/"))
        self.assertTrue(sample_v["_notes"] is None or isinstance(sample_v["_notes"], str))

        sample_l = next(iter(lots.values()))
        self.assertIn("_path", sample_l)
        self.assertIn("_notes", sample_l)
        self.assertIsInstance(sample_l["_path"], str)
        self.assertTrue(sample_l["_path"].startswith("registry/lots/"))
        self.assertTrue(sample_l["_notes"] is None or isinstance(sample_l["_notes"], str))

        stripped = reg.strip_internal_keys(sample_l)
        for meta_key in reg.CARD_METADATA_KEYS:
            self.assertNotIn(meta_key, stripped)

    def test_enum_parity_between_core_schema_board_and_frontend(self) -> None:
        lot_schema = json.loads((REPO_ROOT / "schemas" / "lot.schema.json").read_text(encoding="utf-8"))
        schema_decisions = set(lot_schema["properties"]["decision"]["enum"])
        schema_states = set(lot_schema["properties"]["auction_state"]["enum"])

        # Core registry.py <-> lot.schema.json
        self.assertEqual(set(reg.DECISIONS), schema_decisions)
        self.assertEqual(set(reg.AUCTION_STATES), schema_states)
        self.assertEqual(
            set(reg.PUBLIC_AUCTION_STATES) | set(reg.PARTICIPANT_AUCTION_STATES),
            set(reg.AUCTION_STATES),
        )

        # Core <-> tools/board.py (any new enum value is breaking!)
        self.assertEqual(board.BOARD_HANDLED_DECISIONS, set(reg.DECISIONS))
        self.assertEqual(board.BOARD_HANDLED_AUCTION_STATES, set(reg.AUCTION_STATES))

        # Exhaustive bucket coverage for every (decision, auction_state, matches_any_active) combination
        for dec in reg.DECISIONS:
            for astate in reg.AUCTION_STATES:
                for active in (True, False):
                    bucket = board.classify_board_bucket(dec, astate, matches_any_active=active)
                    self.assertIn(bucket, board.BOARD_BUCKETS)

        # Core <-> docs/common.js STATE & DECISION labels
        common_js = (DOCS_DIR / "common.js").read_text(encoding="utf-8")
        self.assertEqual(_extract_js_names_call(common_js, "DECISION"), set(reg.DECISIONS))
        self.assertEqual(_extract_js_names_call(common_js, "STATE"), set(reg.AUCTION_STATES))

    def test_card_fields_read_by_board_and_frontend_exist_in_schemas(self) -> None:
        for entity, fields in (("lot", LOT_FIELDS_READ), ("vehicle", VEHICLE_FIELDS_READ)):
            schema = json.loads((REPO_ROOT / "schemas" / f"{entity}.schema.json").read_text(encoding="utf-8"))
            missing = sorted(set(fields) - _schema_paths(schema, schema))
            self.assertEqual(missing, [], f"Fields the site reads are missing in schemas/{entity}.schema.json: {missing}")

    def test_thumb_hosts_and_local_pattern_parity_across_core_js_and_csp(self) -> None:
        core_hosts = {h.lower() for h in reg.ALLOWED_THUMB_HOSTS}
        common_js = (DOCS_DIR / "common.js").read_text(encoding="utf-8")
        js_hosts = _extract_js_set_strings(common_js, "THUMB_HOSTS")
        index_csp_hosts = _extract_csp_img_hosts(DOCS_DIR / "index.html")
        lot_csp_hosts = _extract_csp_img_hosts(DOCS_DIR / "lot.html")

        self.assertEqual(js_hosts, core_hosts, "docs/common.js THUMB_HOSTS diverged from registry.ALLOWED_THUMB_HOSTS")
        self.assertEqual(index_csp_hosts, core_hosts, "docs/index.html CSP img-src diverged from registry.ALLOWED_THUMB_HOSTS")
        self.assertEqual(lot_csp_hosts, core_hosts, "docs/lot.html CSP img-src diverged from registry.ALLOWED_THUMB_HOSTS")

        # Local WebP pattern parity
        m_local = re.search(r"const\s+LOCAL_THUMB\s*=\s*/((?:\\/|[^/\r\n])+)/;", common_js)
        self.assertIsNotNone(m_local, "Missing LOCAL_THUMB regex in docs/common.js")
        js_local_re = m_local.group(1).replace(r"\/", "/")
        self.assertEqual(js_local_re, reg.LOCAL_THUMB_RE.pattern)

    def test_searches_have_metadata_for_display_names(self) -> None:
        searches = reg.load_searches(REPO_ROOT)
        self.assertGreater(len(searches), 0)

        for sid, scfg in searches.items():
            site = scfg.get("site") or {}
            self.assertTrue(isinstance(site.get("make"), str) and site["make"].strip(), f"{sid}: missing site.make")
            self.assertTrue(isinstance(site.get("model"), str) and site["model"].strip(), f"{sid}: missing site.model")
            yr = site.get("year")
            self.assertTrue(
                isinstance(yr, list) and len(yr) == 2 and all(isinstance(x, int) for x in yr),
                f"{sid}: site.year must be [from_year, to_year], got {yr!r}",
            )

    def test_decisions_json_contract_between_frontend_workflow_and_core(self) -> None:
        wf_text = (REPO_ROOT / ".github" / "workflows" / "apply_decision.yml").read_text(encoding="utf-8")
        self.assertIn("decisions_json:", wf_text)
        self.assertIn("python3 tools/registry.py apply-batch --env-var DECISIONS_JSON", wf_text)
        # docs/decision.js узнаёт по задаче `apply`, сохранилось ли решение, если публикация упала
        self.assertRegex(wf_text, r"(?m)^  apply:$")

        # Keys emitted by docs/decision.js MUST be accepted by tools/registry.py apply-batch
        decision_js = (DOCS_DIR / "decision.js").read_text(encoding="utf-8")
        ui_emitted_keys = {"lot_id", "decision", "auction_state", "reason", "v_limit_usd", "counteroffer_usd"}
        for key in ui_emitted_keys:
            self.assertIn(key, reg.BATCH_ALLOWED_KEYS, f"Core BATCH_ALLOWED_KEYS missing UI key `{key}`")
            self.assertIn(key, decision_js, f"Expected UI key `{key}` in docs/decision.js")

    def test_live_repo_board_export_matches_frontend_data_json_contract(self) -> None:
        bundle = board.build_board_json(REPO_ROOT)

        self.assertEqual(bundle["schema_version"], 1)
        for root_key in ("schema_version", "generated_at", "commit_sha", "repo", "workflow", "rules", "summary", "searches", "vehicles", "lots"):
            self.assertIn(root_key, bundle)

        self.assertEqual(bundle["workflow"], {
            "apply_decision": "apply_decision.yml",
            "branch": "main",
            "input_name": "decisions_json",
        })

        summary = bundle["summary"]
        self.assertEqual(summary["vehicles_count"], len(bundle["vehicles"]))
        self.assertEqual(summary["lots_count"], len(bundle["lots"]))
        bucket_sum = (
            summary["bidding_count"]
            + summary["watching_count"]
            + summary["new_active_count"]
            + summary["won_count"]
            + summary["rejected_count"]
            + summary["sold_count"]
            + summary["delisted_count"]
            + summary["new_hidden_out_of_criteria_count"]
        )
        self.assertEqual(bucket_sum, summary["lots_count"])

        # Validate every search entry
        for s in bundle["searches"]:
            for sk in ("id", "line", "status", "site", "counts"):
                self.assertIn(sk, s)
            self.assertTrue(s["site"].get("make"))
            self.assertTrue(s["site"].get("model"))
            self.assertIsInstance(s["site"].get("year"), list)

        # Validate every vehicle entry
        for vin, v in bundle["vehicles"].items():
            self.assertEqual(v["vin"], vin)
            for vk in ("make", "model", "year", "trim_display", "lot_ids", "card_path"):
                self.assertIn(vk, v)
            self.assertTrue(str(v["card_path"]).startswith("registry/vehicles/"))

        # Validate every lot entry consumed by docs/board.js and docs/lot.js
        req_lot_keys = (
            "lot_id", "vin", "line", "platform", "url", "iaai_item_id", "card_path",
            "auction_state", "decision", "board_bucket", "effective", "signals",
            "listing", "media", "history", "desire", "repair", "value",
            "warnings_by_domain", "open_questions", "notes",
        )
        req_eff_keys = ("current_bid_usd", "seller_reserve_usd", "buy_now_usd", "sale_type", "live_at_gmt", "timed_at_gmt")
        for lot in bundle["lots"]:
            for lk in req_lot_keys:
                self.assertIn(lk, lot, f"Lot {lot.get('lot_id')} missing key `{lk}`")
            self.assertIn(lot["vin"], bundle["vehicles"], f"Orphan lot {lot['lot_id']} VIN {lot['vin']}")
            self.assertIn(lot["board_bucket"], board.BOARD_BUCKETS)
            self.assertIn(lot["decision"], reg.DECISIONS)
            self.assertIn(lot["auction_state"], reg.AUCTION_STATES)
            self.assertTrue(str(lot["card_path"]).startswith("registry/lots/"))
            for ek in req_eff_keys:
                self.assertIn(ek, lot["effective"])


if __name__ == "__main__":
    unittest.main()
