"""Unit and E2E tests for tools/mini_yaml.py (dump_yaml) and tools/registry.py (SSOT Core)."""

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

import mini_yaml  # noqa: E402
import registry as reg  # noqa: E402


class TestMiniYamlRoundTrip(unittest.TestCase):
    def test_dump_and_load_roundtrip_all_types_and_edge_cases(self) -> None:
        sample = {
            "schema_version": 2,
            "entity": "lot",
            "lot_id": "0-46141803",
            "iaai_item_id": "46641536",
            "flag_true": True,
            "flag_false": False,
            "empty_val": None,
            "zero": 0,
            "float_val": 95.21856,
            "empty_list": [],
            "empty_dict": {},
            "quoted_strings": [
                "",
                "true",
                "null",
                "2021",
                "~950 RPM idle",
                "Collision | Rear",
                "has: colon",
                "has # hash",
                'has "quotes" and \'single\'',
                "https://bid.cars/en/lot/0-46141803",
            ],
            "nested_list_of_dicts": [
                {
                    "auction": "IAAI",
                    "lot_id": "0-46141803",
                    "final_bid_usd": 13000,
                    "sources": ["finalbid", "vinscan"],
                    "conflicts": [],
                },
                {},
            ],
            "map_with_year_keys": {"2021": 45, "2024": 80},
        }
        dumped = mini_yaml.dump_yaml(sample)
        reloaded = mini_yaml.load_yaml_text(dumped)
        self.assertEqual(reloaded, sample)


class TestRegistryLifecycle(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="auctioneer-reg-test-"))
        shutil.copytree(REPO_ROOT / "rules", self.tmp / "rules")
        shutil.copytree(REPO_ROOT / "searches", self.tmp / "searches")
        for sf in (self.tmp / "searches").glob("*.yaml"):
            sf.write_text(
                re.sub(r"(?m)^status:\s+\S+", "status: active", sf.read_text(encoding="utf-8")),
                encoding="utf-8",
                newline="\n",
            )

        # Seed one vehicle + one lot (schema_version: 3)
        self.v_q5 = {
            "schema_version": 3,
            "entity": "vehicle",
            "vin": "WA1EAAFY0P2166632",
            "line": "audi-q5-2021-2024",
            "vehicle": {
                "make": "Audi",
                "model": "Q5",
                "year": 2023,
                "manufacture_year": 2023,
                "manufacture_date_raw": "06/23",
                "trim": "Premium Plus",
                "engine": "45 TFSI",
                "body": "SUV",
                "drive": "AWD",
                "confirmed_packages": [],
                "window_sticker_source": None,
                "first_seen_at": "2026-12-22T07:06:00Z",
            },
            "provenance": {
                "trim": {"source": "vin_rules_high", "actor": "monitor", "lot_id": "0-46141803", "verified_at": "2026-12-22T07:06:00Z", "evidence": None},
                "manufacture_year": {"source": "door_sticker", "actor": "triage", "lot_id": "0-46141803", "verified_at": "2026-12-22T07:06:00Z", "evidence": "B-pillar label 06/23"},
            },
            "external_history_rounds": [],
        }
        self.l1 = {
            "schema_version": 3,
            "entity": "lot",
            "lot_id": "0-46141803",
            "vin": "WA1EAAFY0P2166632",
            "line": "audi-q5-2021-2024",
            "platform": "IAAI",
            "url": "https://bid.cars/en/lot/0-46141803",
            "first_seen_at": "2026-12-22T07:06:00Z",
            "last_seen_at": "2026-12-23T17:40:00Z",
            "first_snapshot": "snapshots/audi-q5-2021-2024/2026-12-22T0706Z.csv",
            "auction_state": "upcoming",
            "decision": "new",
            "decision_reason": None,
            "decision_at": None,
            "v_limit_usd": None,
            "counteroffer_usd": None,
            "listing": {
                "mileage_k": 33,
                "mileage_conf": 100,
                "odometer_status": "Actual",
                "seller": "Progressive",
                "seller_approved": True,
                "seller_status": "insurer",
                "sale_doc": "Salvage (CA)",
                "export_ok": True,
                "location": "Fontana (CA)",
                "damage": "Collision | Rear",
                "secondary_damage": None,
                "secondary_checked": True,
                "vehicle_status": "Run and Drive",
                "airbags": "Intact",
                "keys": "Present",
                "est_min_usd": 11150,
                "est_max_usd": 16620,
                "auction_start_gmt": "2026-12-29 17:30",
                "current_bid_usd": 0,
                "buy_now_usd": 16125,
                "open_questions": [],
            },
            "media": None,
            "history": None,
            "repair": None,
            "value": None,
        }
        reg.save_vehicle_card(self.tmp, self.v_q5, [self.l1])
        reg.save_lot_card(self.tmp, self.l1, self.v_q5, sibling_lots=[self.l1])
        # Seed a sentinel BOARD.md spec file to verify no command ever overwrites it!
        self.board_sentinel = "# BOARD component spec sentinel\n"
        (self.tmp / "BOARD.md").write_text(self.board_sentinel, encoding="utf-8", newline="\n")

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_decision_transitions_and_participant_state_guards(self) -> None:
        # Participant state `counteroffer` rejected when decision is NOT `bidding`
        rc_bad = reg.main(["--repo-root", str(self.tmp), "decide", "--lot", "0-46141803", "--auction-state", "counteroffer", "--counteroffer", "14500"])
        self.assertEqual(rc_bad, reg.EXIT_ERROR)

        # Valid: new -> bidding + counteroffer
        rc_ok = reg.main([
            "--repo-root", str(self.tmp), "decide",
            "--lot", "0-46141803",
            "--decision", "bidding",
            "--auction-state", "counteroffer",
            "--v-limit", "13500",
            "--counteroffer", "14500",
        ])
        self.assertEqual(rc_ok, 0)
        lot = reg.load_all_lots(self.tmp)["0-46141803"]
        self.assertEqual(lot["decision"], "bidding")
        self.assertEqual(lot["auction_state"], "counteroffer")
        self.assertEqual(lot["v_limit_usd"], 13500)
        self.assertEqual(lot["counteroffer_usd"], 14500)

        # Public/final state enum invariants (Stage 4: delisted replaces disappeared)
        self.assertIn("delisted", reg.PUBLIC_AUCTION_STATES)
        self.assertNotIn("disappeared", reg.PUBLIC_AUCTION_STATES)
        self.assertIn("delisted", reg.FINAL_AUCTION_STATES)

        # Public history update must NOT downgrade `counteroffer` to `pending_result` in same round
        self.assertEqual(reg.merge_auction_state("counteroffer", "pending_result", "bidding"), "counteroffer")
        self.assertEqual(reg.merge_auction_state("counteroffer", "delisted", "bidding"), "counteroffer")
        # Public history update must NOT downgrade `won` to `sold` or `delisted`
        self.assertEqual(reg.merge_auction_state("won", "sold", "bidding"), "won")
        self.assertEqual(reg.merge_auction_state("won", "delisted", "bidding"), "won")
        # Terminal `sold` must NOT be downgraded by lagging public listings (`upcoming` / `pending_result` / `delisted`)
        self.assertEqual(reg.merge_auction_state("sold", "upcoming", "watching"), "sold")
        self.assertEqual(reg.merge_auction_state("sold", "pending_result", "new"), "sold")
        self.assertEqual(reg.merge_auction_state("sold", "delisted", "new"), "sold")
        # Confirmed `delisted` is protected from lagging signals, but reopens on confirmed new future round
        self.assertEqual(reg.merge_auction_state("delisted", "pending_result", "new"), "delisted")
        self.assertEqual(reg.merge_auction_state("delisted", "not_sold", "watching"), "delisted")
        self.assertEqual(reg.merge_auction_state("delisted", "upcoming", "new", has_new_future_round=False), "delisted")
        self.assertEqual(reg.merge_auction_state("delisted", "upcoming", "new", has_new_future_round=True), "upcoming")
        self.assertEqual(reg.merge_auction_state("delisted", "live", "watching", has_new_future_round=True), "live")
        # Confirmed `not_sold` transitions to `upcoming` if relisted
        self.assertEqual(reg.merge_auction_state("not_sold", "upcoming", "watching"), "upcoming")
        # Refused -> upcoming allowed ONLY when genuinely new future round opens
        self.assertEqual(reg.merge_auction_state("refused", "not_sold", "bidding"), "refused")
        self.assertEqual(reg.merge_auction_state("refused", "upcoming", "bidding", has_new_future_round=True), "upcoming")
        self.assertEqual((self.tmp / "BOARD.md").read_text(encoding="utf-8"), self.board_sentinel)

        # Refused -> owner can move bidding -> watching (waiting for next round) or rejected
        rc_ref = reg.main(["--repo-root", str(self.tmp), "decide", "--lot", "0-46141803", "--auction-state", "refused"])
        self.assertEqual(rc_ref, 0)
        rc_back = reg.main(["--repo-root", str(self.tmp), "decide", "--lot", "0-46141803", "--decision", "watching", "--auction-state", "not_sold"])
        self.assertEqual(rc_back, 0)
        self.assertEqual(reg.load_all_lots(self.tmp)["0-46141803"]["decision"], "watching")
        self.assertEqual((self.tmp / "BOARD.md").read_text(encoding="utf-8"), self.board_sentinel)

    def test_sync_vehicles_cli_updates_stale_backlinks_and_board_commands_removed(self) -> None:
        import contextlib
        import io

        # Verify `board` and `export-json` subcommands were removed cleanly from tools/registry.py (moved to tools/board.py)
        self.assertFalse(hasattr(reg, "build_board_json"))
        for removed_cmd in ("board", "export-json"):
            err_buf = io.StringIO()
            with contextlib.redirect_stderr(err_buf):
                with self.assertRaises(SystemExit) as cm:
                    reg.main(["--repo-root", str(self.tmp), removed_cmd])
            self.assertEqual(cm.exception.code, 2)

        # Simulate stale vehicle ## Лоты table and verify `sync-vehicles --out` updates it cleanly
        vpath = self.tmp / "registry" / "vehicles" / "audi-q5-2021-2024" / "WA1EAAFY0P2166632.md"
        stale_v = vpath.read_text(encoding="utf-8").replace("`upcoming`", "`stale_marker`", 1)
        vpath.write_text(stale_v, encoding="utf-8", newline="\n")

        out_rep = self.tmp / "sync_report.json"
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = reg.main(["--repo-root", str(self.tmp), "sync-vehicles", "--out", str(out_rep)])
        self.assertEqual(rc, 0)
        rep = json.loads(out_rep.read_text(encoding="utf-8"))
        self.assertEqual(rep["status"], "ok")
        self.assertEqual(rep["updated_count"], 1)
        self.assertEqual(rep["modified_files"], ["registry/vehicles/audi-q5-2021-2024/WA1EAAFY0P2166632.md"])
        self.assertEqual(rep["commit_subject"], "Sync vehicle backlinks: 1 vehicle(s)")
        self.assertNotIn("stale_marker", vpath.read_text(encoding="utf-8"))
        self.assertEqual((self.tmp / "BOARD.md").read_text(encoding="utf-8"), self.board_sentinel)

    def test_audit_detects_orphan_lot(self) -> None:
        self.assertEqual(reg.main(["--repo-root", str(self.tmp), "audit"]), 0)
        # Remove vehicle card -> audit must fail with orphan error
        (self.tmp / "registry" / "vehicles" / "audi-q5-2021-2024" / "WA1EAAFY0P2166632.md").unlink()
        self.assertEqual(reg.main(["--repo-root", str(self.tmp), "audit"]), reg.EXIT_AUDIT_FAIL)

    def test_audit_validates_history_sources_and_renders_links(self) -> None:
        self.l1["history"] = {
            "iaai_item_id": "46641536",
            "last_checked_at": "2026-12-25T10:00:00Z",
            "sold_confirmed": False,
            "latest_status": "Upcoming",
            "sale_type": "On Approval",
            "seller_reserve_usd": 16125,
            "current_resolved": {"current_bid_usd": 0, "seller_reserve_usd": 16125, "buy_now_usd": 16125},
            "rounds": [],
            "unresolved_conflicts": [],
            "sources": [
                {"id": "iaai", "name": "IAA / IAAI", "url": "https://www.iaai.com/vehicledetail/46641536~US"},
                {"id": "vinscan", "name": "VinScan.ge", "url": "https://vinscan.ge/vin/WA1EAAFY0P2166632"},
            ],
            "coverage": {"iaai": "Data found", "vinscan": "Data found", "finalbid": "No records"},
        }
        reg.save_lot_card(self.tmp, self.l1, self.v_q5, sibling_lots=[self.l1])
        self.assertEqual(reg.main(["--repo-root", str(self.tmp), "audit"]), 0)
        txt = (self.tmp / "registry" / "lots" / "audi-q5-2021-2024" / "0-46141803.md").read_text(encoding="utf-8")
        self.assertIn("**Источники истории:** [IAA / IAAI](https://www.iaai.com/vehicledetail/46641536~US) · [VinScan.ge](https://vinscan.ge/vin/WA1EAAFY0P2166632)", txt)
        self.assertNotIn("FinalBid", txt)

        # Invalid URL in history.sources must fail audit
        self.l1["history"]["sources"].append({"id": "bad", "name": "Bad", "url": "not-a-url"})
        reg.save_lot_card(self.tmp, self.l1, self.v_q5, sibling_lots=[self.l1])
        self.assertEqual(reg.main(["--repo-root", str(self.tmp), "audit"]), reg.EXIT_AUDIT_FAIL)

    def test_apply_batch_atomic_validation_and_counteroffer_invariants(self) -> None:
        # 1) Atomic rollback: batch with valid item #1 + invalid item #2 mutates NOTHING on disk
        bad_batch = [
            {"lot_id": "0-46141803", "decision": "watching", "reason": "Looks good"},
            {"lot_id": "0-46141803", "decision": "watching", "auction_state": "counteroffer", "counteroffer_usd": 15000},
        ]
        bad_file = self.tmp / "bad_batch.json"
        bad_file.write_text(json.dumps(bad_batch), encoding="utf-8")
        self.assertEqual(reg.main(["--repo-root", str(self.tmp), "apply-batch", "--file", str(bad_file)]), reg.EXIT_ERROR)
        self.assertEqual(reg.load_all_lots(self.tmp)["0-46141803"]["decision"], "new")

        # 2) Valid batch via env var: new -> bidding + counteroffer + v_limit
        import os

        good_batch = [
            {
                "lot_id": "0-46141803",
                "decision": "bidding",
                "auction_state": "counteroffer",
                "v_limit_usd": 14650,
                "counteroffer_usd": 15500,
                "reason": "Insurance counteroffer",
            }
        ]
        os.environ["TEST_AUCTIONEER_BATCH"] = json.dumps(good_batch)
        try:
            self.assertEqual(
                reg.main(["--repo-root", str(self.tmp), "apply-batch", "--env-var", "TEST_AUCTIONEER_BATCH"]),
                0,
            )
        finally:
            os.environ.pop("TEST_AUCTIONEER_BATCH", None)

        lot_after = reg.load_all_lots(self.tmp)["0-46141803"]
        self.assertEqual(lot_after["decision"], "bidding")
        self.assertEqual(lot_after["auction_state"], "counteroffer")
        self.assertEqual(lot_after["v_limit_usd"], 14650)
        self.assertEqual(lot_after["counteroffer_usd"], 15500)
        self.assertEqual(lot_after["decision_reason"], "Insurance counteroffer")
        self.assertEqual((self.tmp / "BOARD.md").read_text(encoding="utf-8"), self.board_sentinel)
        self.assertEqual(reg.main(["--repo-root", str(self.tmp), "audit"]), 0)

        # 3) Exit bidding+counteroffer -> watching+not_sold with v_limit reset (0 -> null) & auto-cleared counteroffer
        exit_batch = self.tmp / "exit_batch.json"
        exit_batch.write_text(json.dumps({
            "lot_id": "0-46141803",
            "decision": "watching",
            "auction_state": "not_sold",
            "v_limit_usd": 0,
            "reason": "",
        }), encoding="utf-8")
        self.assertEqual(reg.main(["--repo-root", str(self.tmp), "apply-batch", "--file", str(exit_batch)]), 0)
        lot_exit = reg.load_all_lots(self.tmp)["0-46141803"]
        self.assertEqual(lot_exit["decision"], "watching")
        self.assertEqual(lot_exit["auction_state"], "not_sold")
        self.assertIsNone(lot_exit["v_limit_usd"])
        self.assertIsNone(lot_exit["counteroffer_usd"])
        self.assertIsNone(lot_exit["decision_reason"])
        self.assertEqual(reg.main(["--repo-root", str(self.tmp), "audit"]), 0)

        # 4) counteroffer_usd strictly rejected unless decision=bidding AND auction_state=counteroffer
        #    (in decide, apply-batch, and audit!)
        self.assertEqual(
            reg.main(["--repo-root", str(self.tmp), "decide", "--lot", "0-46141803", "--counteroffer", "15000"]),
            reg.EXIT_ERROR,
        )
        self.assertEqual(
            reg.main(["--repo-root", str(self.tmp), "decide", "--lot", "0-46141803", "--decision", "bidding", "--counteroffer", "15000"]),
            reg.EXIT_ERROR,
        )
        co_bad = self.tmp / "co_bad.json"
        co_bad.write_text(json.dumps({"lot_id": "0-46141803", "decision": "watching", "counteroffer_usd": 15000}), encoding="utf-8")
        self.assertEqual(reg.main(["--repo-root", str(self.tmp), "apply-batch", "--file", str(co_bad)]), reg.EXIT_ERROR)
        co_bad2 = self.tmp / "co_bad2.json"
        co_bad2.write_text(json.dumps({"lot_id": "0-46141803", "decision": "bidding", "auction_state": "upcoming", "counteroffer_usd": 15000}), encoding="utf-8")
        self.assertEqual(reg.main(["--repo-root", str(self.tmp), "apply-batch", "--file", str(co_bad2)]), reg.EXIT_ERROR)

        # Manually corrupting counteroffer_usd outside bidding+counteroffer must fail audit
        corrupt = reg.load_all_lots(self.tmp)["0-46141803"]
        corrupt["counteroffer_usd"] = 15000
        reg.save_lot_card(self.tmp, corrupt, self.v_q5, sibling_lots=[corrupt])
        self.assertEqual(reg.main(["--repo-root", str(self.tmp), "audit"]), reg.EXIT_AUDIT_FAIL)

    def test_t6_vehicle_facts_precedence_authorization_validation_and_owner_override(self) -> None:
        q5_rules = mini_yaml.load_yaml_file(self.tmp / "rules" / "audi-q5-2021-2024.yaml")
        q5_search = reg.load_searches(self.tmp)["audi-q5-2021-2024"]
        sc_cfg = reg.load_scoring_config(self.tmp)
        v = reg.load_all_vehicles(self.tmp)["WA1EAAFY0P2166632"]

        # 1) monitor is forbidden from writing manufacture_year or confirmed_packages
        with self.assertRaises(PermissionError):
            reg.apply_vehicle_facts(v, facts={"manufacture_year": 2022}, source="vin_rules_high", actor="monitor", observed_at="2026-12-27T00:00:00Z")
        with self.assertRaises(PermissionError):
            reg.apply_vehicle_facts(v, facts={"confirmed_packages": ["convenience"]}, source="vin_rules_high", actor="monitor", observed_at="2026-12-27T00:00:00Z")

        # 2) triage is forbidden from confirmed_packages, conflicting mfg year/raw, or missing evidence
        with self.assertRaises(PermissionError):
            reg.apply_vehicle_facts(v, facts={"confirmed_packages": ["convenience"]}, source="triage_visual", actor="triage", observed_at="2026-12-27T00:00:00Z", evidence="photo")
        with self.assertRaises(ValueError):
            reg.apply_vehicle_facts(
                v, facts={"manufacture_year": 2021, "manufacture_date_raw": "11/20"},
                source="door_sticker", actor="triage", observed_at="2026-12-27T00:00:00Z", evidence="photo 8",
            )
        with self.assertRaises(ValueError):
            reg.apply_vehicle_facts(
                v, facts={"trim": "Prestige"}, source="triage_visual", actor="triage", observed_at="2026-12-27T00:00:00Z",
                model_rules=q5_rules, search_cfg=q5_search, scoring_cfg=sc_cfg, evidence=None,
            )

        # 3) triage_visual (rank 50) upgrades vin_rules_high (rank 40); subsequent monitor vin_rules_high (rank 40) cannot downgrade!
        res_up = reg.apply_vehicle_facts(
            v, facts={"trim": "Prestige"}, source="triage_visual", actor="triage", observed_at="2026-12-27T01:00:00Z",
            model_rules=q5_rules, search_cfg=q5_search, scoring_cfg=sc_cfg, lot_id="0-46141803", evidence="Photo 5: HUD + matrix headlights",
        )
        self.assertTrue(res_up["changed"])
        self.assertIn("trim", res_up["applied"])
        self.assertEqual(v["vehicle"]["trim"], "Prestige")
        self.assertEqual(v["provenance"]["trim"]["evidence"], "Photo 5: HUD + matrix headlights")

        res_down = reg.apply_vehicle_facts(
            v, facts={"trim": "Premium"}, source="vin_rules_high", actor="monitor", observed_at="2026-12-27T02:00:00Z",
            model_rules=q5_rules, search_cfg=q5_search, scoring_cfg=sc_cfg, lot_id="0-46141803",
        )
        self.assertFalse(res_down["changed"])
        self.assertEqual(v["vehicle"]["trim"], "Prestige")
        self.assertIn("trim", res_down["skipped_lower_precedence"])

        # 4) Owner CLI `vehicle-set` (rank 80) overrides everything cleanly and updates linked lot card + BOARD
        rc_own = reg.main([
            "--repo-root", str(self.tmp), "vehicle-set",
            "--vin", "WA1EAAFY0P2166632",
            "--trim", "Premium",
            "--packages", "convenience,panoramic_sunroof",
            "--sticker-source", "Monroney PDF",
            "--evidence", "Confirmed from dealer Monroney",
        ])
        self.assertEqual(rc_own, 0)
        v_own = reg.load_all_vehicles(self.tmp)["WA1EAAFY0P2166632"]
        self.assertEqual(v_own["vehicle"]["trim"], "Premium")
        self.assertEqual(v_own["vehicle"]["confirmed_packages"], ["convenience", "panoramic_sunroof"])
        self.assertEqual(v_own["provenance"]["trim"]["source"], "owner")
        self.assertEqual((self.tmp / "BOARD.md").read_text(encoding="utf-8"), self.board_sentinel)
        self.assertEqual(reg.main(["--repo-root", str(self.tmp), "audit"]), 0)

    def test_t7_staleness_warning_when_mfg_year_changes_after_value_or_repair(self) -> None:
        import scoring as sc  # noqa: WPS433

        lot = reg.load_all_lots(self.tmp)["0-46141803"]
        v = reg.load_all_vehicles(self.tmp)["WA1EAAFY0P2166632"]
        lot["repair"] = {
            "evaluated": True, "r_display": 10.0, "evaluated_at": "2026-12-26T10:00:00Z",
            "gates": [{"code": "my2021_manufacture_year_unverified", "severity": "warning", "message": "unverified"}],
            "blocking_issues": [],
        }
        lot["value"] = {
            "status": "full", "reference_bid_usd": 12000, "evaluated_at": "2026-12-26T10:00:00Z",
            "customs": {"manufacture_year": 2023},
        }
        reg.save_lot_card(self.tmp, lot, v, sibling_lots=[lot])

        # Update manufacture_year to 2022 via owner override -> invalidates value (calculated for 2023) & repair MY gate!
        reg.apply_vehicle_facts(
            v, facts={"manufacture_year": 2022, "manufacture_date_raw": "12/22"},
            source="owner", actor="owner", observed_at="2026-12-27T12:00:00Z", evidence="Updated label",
        )
        reg.save_vehicle_card(self.tmp, v, [lot])
        reg.rerender_lots_for_vin(self.tmp, "WA1EAAFY0P2166632")

        wbd = reg.collect_lot_warnings(lot, v)
        self.assertEqual(len(wbd["staleness"]), 2)
        self.assertTrue(any("VALUE" in w for w in wbd["staleness"]))
        self.assertTrue(any("REPAIR" in w for w in wbd["staleness"]))
        flat_oqs = reg.flatten_open_questions(wbd, include_history_and_repair=False)
        self.assertTrue(any("VALUE" in q for q in flat_oqs))

        # Reflected in scoring.py plan missing_inputs
        plan_out = self.tmp / "sc_plan.json"
        self.assertEqual(sc.main(["--repo-root", str(self.tmp), "plan", "--axis", "all", "--lots", "0-46141803", "--out", str(plan_out)]), 0)
        plan = json.loads(plan_out.read_text(encoding="utf-8"))
        self.assertIn("value:stale_manufacture_year_changed", plan["lots"][0]["missing_inputs"])
        self.assertIn("repair:stale_my2021_gate_resolved", plan["lots"][0]["missing_inputs"])

    def test_t8_migrate_v2_to_v3_idempotency_and_notes_preservation(self) -> None:
        import migrate_v2_to_v3 as mig  # noqa: WPS433

        mig_root = Path(tempfile.mkdtemp(prefix="auctioneer-mig-test-"))
        self.addCleanup(lambda: shutil.rmtree(mig_root, ignore_errors=True))
        for sub in ("rules", "searches"):
            shutil.copytree(REPO_ROOT / sub, mig_root / sub)
        for sf in (mig_root / "searches").glob("*.yaml"):
            sf.write_text(
                re.sub(r"(?m)^status:\s+\S+", "status: active", sf.read_text(encoding="utf-8")),
                encoding="utf-8",
                newline="\n",
            )

        # Write a raw v2 vehicle (MY2021 Q3 confirmed 2020) + raw v2 lot with legacy open_questions, thumb_url, desire, iaai_item_id, and manual note!
        v2_veh = mig_root / "registry" / "vehicles" / "audi-q3-2021-2024" / "WA1DECF3XM1021745.md"
        v2_veh.parent.mkdir(parents=True, exist_ok=True)
        v2_veh.write_text(
            "---\nschema_version: 2\nentity: vehicle\nvin: WA1DECF3XM1021745\nline: audi-q3-2021-2024\n"
            "vehicle:\n  make: Audi\n  model: Q3\n  year: 2021\n  manufacture_year: 2020\n  manufacture_date_raw: '09/20'\n"
            "  trim: Premium\n  engine: 45 TFSI\n  body: SUV\n  drive: AWD\n  confirmed_packages: []\n"
            "  window_sticker_source: null\n  first_seen_at: 2026-12-22T07:06:00Z\nexternal_history_rounds: []\n---\n\n# Q3\n",
            encoding="utf-8",
            newline="\n",
        )
        v2_lot = mig_root / "registry" / "lots" / "audi-q3-2021-2024" / "0-46543770.md"
        v2_lot.parent.mkdir(parents=True, exist_ok=True)
        v2_lot.write_text(
            "---\nschema_version: 2\nentity: lot\nlot_id: 0-46543770\nvin: WA1DECF3XM1021745\nline: audi-q3-2021-2024\n"
            "platform: IAAI\nurl: https://bid.cars/en/lot/0-46543770\niaai_item_id: '46543770'\n"
            "first_seen_at: 2026-12-22T07:06:00Z\nlast_seen_at: 2026-12-27T00:00:00Z\nfirst_snapshot: null\n"
            "auction_state: upcoming\ndecision: new\ndecision_reason: null\ndecision_at: null\nv_limit_usd: null\ncounteroffer_usd: null\n"
            "listing:\n  mileage_k: 40\n  mileage_conf: 100\n  odometer_status: Actual\n  seller: Geico\n  seller_approved: true\n"
            "  seller_status: insurer\n  sale_doc: Salvage (OH)\n  export_ok: true\n  location: Columbus (OH)\n  damage: Front end\n"
            "  secondary_damage: None\n  secondary_checked: true\n  vehicle_status: Run and Drive\n  airbags: Intact\n  keys: Present\n"
            "  est_min_usd: 8000\n  est_max_usd: 12000\n  auction_start_gmt: 2026-12-30 14:30\n  current_bid_usd: 0\n  buy_now_usd: null\n"
            "  thumb_url: https://vis.iaai.com/resizer?imageKeys=abc&width=400&height=300\n  thumb_fallback_url: https://vinscan.ge/api/img/abc.webp?w=400\n"
            "history:\n  last_checked_at: 2026-12-26T12:00:00Z\n  sold_confirmed: false\n  latest_status: Upcoming\n  sale_type: On Approval\n  seller_reserve_usd: null\n  current_resolved: {}\n  rounds: []\n  unresolved_conflicts: []\n  sources: []\n  coverage: {}\n"
            "desire:\n  d_raw: 72.186667\n  d_display: 72.2\n  d_min: 72.2\n  d_max: 72.2\n  provisional: false\n  missing: []\n"
            "repair: null\nvalue: null\n"
            "open_questions:\n"
            "  - 'Фактический год выпуска 2020 (шильдик `09/20`): при декларировании в 2027 г. возраст > 6 лет, тройной акциз Грузии (+~$2 300).'\n"
            "  - 'Уверенность по пробегу 4% (71k mi).'\n"
            "  - 'Ручная заметка аналитика: проверить правую дверь.'\n"
            "---\n\n# Q3 Lot\n",
            encoding="utf-8",
            newline="\n",
        )

        # First migration run
        rep1 = mig.migrate_registry(mig_root, write=True)
        self.assertEqual(rep1["vehicles_migrated"], 1)
        self.assertEqual(rep1["lots_migrated"], 1)
        self.assertEqual(rep1["desire_mismatches_count"], 0)
        self.assertEqual(reg.main(["--repo-root", str(mig_root), "audit"]), 0)

        lot_v3 = reg.load_all_lots(mig_root)["0-46543770"]
        self.assertEqual(lot_v3["schema_version"], 3)
        self.assertNotIn("desire", lot_v3)
        self.assertNotIn("open_questions", lot_v3)
        self.assertNotIn("iaai_item_id", lot_v3)
        self.assertEqual(lot_v3["listing"]["open_questions"], ["Уверенность по пробегу 4% (71k mi)."])
        self.assertEqual(lot_v3["media"]["thumb_url"], "https://vis.iaai.com/resizer?imageKeys=abc&width=400&height=300")
        self.assertEqual(lot_v3["history"]["iaai_item_id"], "46543770")
        lot_md = v2_lot.read_text(encoding="utf-8")
        self.assertIn("Ручная заметка аналитика: проверить правую дверь.", lot_md)
        self.assertIn("тройной акциз Грузии", lot_md)

        # Second migration run MUST be strictly idempotent (0 files written!)
        rep2 = mig.migrate_registry(mig_root, write=True)
        self.assertEqual(rep2["files_written"], 0)
        self.assertEqual(rep2["vehicles_already_v3"], 1)
        self.assertEqual(rep2["lots_already_v3"], 1)
        self.assertEqual(reg.main(["--repo-root", str(mig_root), "audit"]), 0)

    def test_decode_source_to_provenance_vpic_fallback_and_non_resolved_guards(self) -> None:
        # Clean vPIC fallback resolution maps to `vpic` (rank 20)
        self.assertEqual(reg.decode_source_to_provenance("vpic", "vpic"), "vpic")
        self.assertEqual(reg.decode_source_to_provenance("vpic_fallback", "vpic"), "vpic")
        self.assertEqual(reg.decode_source_to_provenance("vpic_fallback", "low"), "vpic")
        self.assertEqual(reg.decode_source_to_provenance("rules", "vpic"), "vpic")

        # Non-resolved vPIC statuses MUST stay `vin_rules_low` (rank 10), never promoted to `vpic`
        self.assertEqual(reg.decode_source_to_provenance("vpic_unmapped", "unknown"), "vin_rules_low")
        self.assertEqual(reg.decode_source_to_provenance("vpic_ambiguous", "unknown"), "vin_rules_low")
        self.assertEqual(reg.decode_source_to_provenance("vpic_mismatch", "low"), "vin_rules_low")
        self.assertEqual(reg.decode_source_to_provenance("vpic_error", "high"), "vin_rules_low")

        # Local rules mapping unchanged
        self.assertEqual(reg.decode_source_to_provenance("rules", "high"), "vin_rules_high")
        self.assertEqual(reg.decode_source_to_provenance("rules", "medium"), "vin_rules_medium")
        self.assertEqual(reg.decode_source_to_provenance("rules", "low"), "vin_rules_low")
        self.assertEqual(reg.decode_source_to_provenance("rules", "unknown"), "vin_rules_low")

    def test_create_vehicle_does_not_fabricate_body_or_drive_for_unknown_vin(self) -> None:
        v = reg.create_vehicle(
            vin="WA1ZZAFY5R2099901",
            line="audi-q5-2021-2024",
            make="Audi",
            model="Q5",
            year=2024,
            trim="unknown",
            engine=None,
            body=None,
            drive=None,
            observed_at="2026-12-28T14:00:00Z",
            source="vin_rules_low",
            actor="monitor",
            lot_id="1-99000001",
        )
        self.assertIsNone(v["vehicle"]["body"])
        self.assertIsNone(v["vehicle"]["drive"])
        self.assertNotIn("body", v["provenance"])
        self.assertNotIn("drive", v["provenance"])
        reg.save_vehicle_card(self.tmp, v, [])
        self.assertEqual(reg.main(["--repo-root", str(self.tmp), "audit"]), 0)

    def test_pure_python_git_head_sha_reads_loose_packed_detached_and_none(self) -> None:
        import subprocess

        # 1) Non-git directory -> None
        self.assertIsNone(reg._git_head_sha(self.tmp))

        def _git(cwd: Path, *args: str) -> str:
            return subprocess.run(
                ["git", *args], cwd=str(cwd), text=True, capture_output=True, check=True
            ).stdout.strip()

        repo = Path(tempfile.mkdtemp(prefix="auctioneer-gitsha-"))
        self.addCleanup(lambda: shutil.rmtree(repo, ignore_errors=True))
        _git(repo, "init", "-b", "main")
        _git(repo, "config", "user.name", "Test")
        _git(repo, "config", "user.email", "test@example.com")
        # Unborn HEAD -> None
        self.assertIsNone(reg._git_head_sha(repo))

        (repo / "a.txt").write_text("hello\n", encoding="utf-8")
        _git(repo, "add", "a.txt")
        _git(repo, "commit", "-m", "First")
        expected_sha = _git(repo, "rev-parse", "HEAD")
        # 2) Loose ref
        self.assertEqual(reg._git_head_sha(repo), expected_sha)

        # 3) Packed ref only (prune loose refs)
        _git(repo, "pack-refs", "--all", "--prune")
        self.assertFalse((repo / ".git" / "refs" / "heads" / "main").exists())
        self.assertEqual(reg._git_head_sha(repo), expected_sha)

        # 4) Detached HEAD
        _git(repo, "checkout", "--detach", expected_sha)
        self.assertEqual(reg._git_head_sha(repo), expected_sha)

    def test_decide_apply_batch_and_vehicle_set_report_contract_with_git_sync(self) -> None:
        import subprocess
        import git_sync  # noqa: WPS433

        origin = Path(tempfile.mkdtemp(prefix="auctioneer-reg-origin-"))
        scratch = Path(tempfile.mkdtemp(prefix="auctioneer-reg-scratch-"))
        self.addCleanup(lambda: shutil.rmtree(origin, ignore_errors=True))
        self.addCleanup(lambda: shutil.rmtree(scratch, ignore_errors=True))

        def _git(cwd: Path, *args: str) -> str:
            return subprocess.run(
                ["git", *args], cwd=str(cwd), text=True, capture_output=True, check=True
            ).stdout.strip()

        (self.tmp / ".github").mkdir(parents=True, exist_ok=True)
        shutil.copy2(REPO_ROOT / ".github" / "ownership.json", self.tmp / ".github" / "ownership.json")
        _git(origin, "init", "--bare", "-b", "main")
        _git(self.tmp, "init", "-b", "main")
        _git(self.tmp, "config", "user.name", "Registry Bot")
        _git(self.tmp, "config", "user.email", "registry@example.com")
        _git(self.tmp, "remote", "add", "origin", str(origin))
        _git(self.tmp, "add", ".")
        _git(self.tmp, "commit", "-m", "Seed")
        _git(self.tmp, "push", "-u", "origin", "main")

        # 1) decide --out -> git_sync publish --from-report
        dec_rep = scratch / "decide.json"
        self.assertEqual(
            reg.main(["--repo-root", str(self.tmp), "decide", "--lot", "0-46141803", "--decision", "watching", "--out", str(dec_rep)]),
            0,
        )
        dec_data = json.loads(dec_rep.read_text(encoding="utf-8"))
        self.assertEqual(dec_data["status"], "ok")
        self.assertEqual(dec_data["updated_count"], 1)
        self.assertIn("registry/lots/audi-q5-2021-2024/0-46141803.md", dec_data["modified_files"])
        self.assertIn("registry/vehicles/audi-q5-2021-2024/WA1EAAFY0P2166632.md", dec_data["modified_files"])
        self.assertTrue(dec_data["commit_subject"].startswith("Decision update: 1 lot(s)"))
        self.assertEqual(dec_data["commit_body"], "")
        self.assertEqual(git_sync.main(["publish", "--zone", "core", "--repo-root", str(self.tmp), "--from-report", str(dec_rep)]), 0)
        self.assertEqual(_git(self.tmp, "status", "--porcelain"), "")

        # 2) apply-batch --out -> git_sync publish --from-report
        batch_in = scratch / "batch.json"
        batch_in.write_text(json.dumps([{"lot_id": "0-46141803", "decision": "bidding", "v_limit_usd": 14000}]), encoding="utf-8")
        batch_rep = scratch / "batch_rep.json"
        self.assertEqual(
            reg.main(["--repo-root", str(self.tmp), "apply-batch", "--file", str(batch_in), "--out", str(batch_rep)]),
            0,
        )
        batch_data = json.loads(batch_rep.read_text(encoding="utf-8"))
        self.assertEqual(batch_data["updated_count"], 1)
        self.assertEqual(len(batch_data["updated"]), 1)
        self.assertIn("registry/lots/audi-q5-2021-2024/0-46141803.md", batch_data["modified_files"])
        self.assertEqual(git_sync.main(["publish", "--zone", "core", "--repo-root", str(self.tmp), "--from-report", str(batch_rep)]), 0)
        self.assertEqual(_git(self.tmp, "status", "--porcelain"), "")

        # 3) vehicle-set --out -> git_sync publish --from-report
        vs_rep = scratch / "vehicle_set.json"
        self.assertEqual(
            reg.main([
                "--repo-root", str(self.tmp), "vehicle-set",
                "--vin", "WA1EAAFY0P2166632", "--trim", "Prestige",
                "--evidence", "Owner confirmed Monroney", "--out", str(vs_rep),
            ]),
            0,
        )
        vs_data = json.loads(vs_rep.read_text(encoding="utf-8"))
        self.assertEqual(vs_data["commit_subject"], "Vehicle passport update: WA1EAAFY0P2166632")
        self.assertIn("registry/vehicles/audi-q5-2021-2024/WA1EAAFY0P2166632.md", vs_data["modified_files"])
        self.assertIn("registry/lots/audi-q5-2021-2024/0-46141803.md", vs_data["modified_files"])
        self.assertEqual(git_sync.main(["publish", "--zone", "core", "--repo-root", str(self.tmp), "--from-report", str(vs_rep)]), 0)
        self.assertEqual(_git(self.tmp, "status", "--porcelain"), "")
        self.assertEqual(len(_git(self.tmp, "log", "--oneline").splitlines()), 4)

    def test_lot_effective_prices_prefers_fresher_source_and_guards_round_fallback(self) -> None:
        base_lot = {
            "auction_state": "upcoming",
            "last_seen_at": "2027-01-01T13:05:00Z",
            "listing": {
                "auction_start_gmt": "2027-01-04 15:30",
                "current_bid_usd": 15500,
                "buy_now_usd": 13750,
            },
            "history": {
                "last_checked_at": "2026-12-25T12:00:00Z",
                "sale_type": "On Minimum Bid",
                "seller_reserve_usd": 14900,
                "current_resolved": {
                    "live_at_gmt": "2026-12-28T15:30:00Z",
                    "timed_at_gmt": "2026-12-28T13:00:00Z",
                    "current_bid_usd": 25,
                    "buy_now_usd": 16975,
                    "seller_reserve_usd": 14900,
                    "sale_type": "On Minimum Bid",
                },
            },
        }

        # 1) listing is newer (active, rescheduled date): date, bid, Buy Now from listing; stale timed_at_gmt cleared
        p1 = reg.lot_effective_prices(base_lot)
        self.assertEqual(p1["live_at_gmt"], "2027-01-04 15:30")
        self.assertIsNone(p1["timed_at_gmt"])
        self.assertEqual(p1["current_bid_usd"], 15500)
        self.assertEqual(p1["buy_now_usd"], 13750)
        self.assertEqual(p1["seller_reserve_usd"], 14900)
        self.assertEqual(p1["sale_type"], "On Minimum Bid")

        # 2) history is newer: everything from history
        lot_hist_newer = json.loads(json.dumps(base_lot))
        lot_hist_newer["last_seen_at"] = "2026-12-24T10:00:00Z"
        p2 = reg.lot_effective_prices(lot_hist_newer)
        self.assertEqual(p2["live_at_gmt"], "2026-12-28T15:30:00Z")
        self.assertEqual(p2["timed_at_gmt"], "2026-12-28T13:00:00Z")
        self.assertEqual(p2["current_bid_usd"], 25)
        self.assertEqual(p2["buy_now_usd"], 16975)

        # 3) final auction_state (`sold`), even if listing is newer: everything from history
        lot_sold = json.loads(json.dumps(base_lot))
        lot_sold["auction_state"] = "sold"
        p3 = reg.lot_effective_prices(lot_sold)
        self.assertEqual(p3["live_at_gmt"], "2026-12-28T15:30:00Z")
        self.assertEqual(p3["timed_at_gmt"], "2026-12-28T13:00:00Z")
        self.assertEqual(p3["current_bid_usd"], 25)
        self.assertEqual(p3["buy_now_usd"], 16975)

        # 4) listing is newer, bid & Buy Now empty, round date changed: return None (do not carry over stale round)
        lot_diff_empty = json.loads(json.dumps(base_lot))
        lot_diff_empty["listing"]["current_bid_usd"] = None
        lot_diff_empty["listing"]["buy_now_usd"] = None
        p4 = reg.lot_effective_prices(lot_diff_empty)
        self.assertEqual(p4["live_at_gmt"], "2027-01-04 15:30")
        self.assertIsNone(p4["timed_at_gmt"])
        self.assertIsNone(p4["current_bid_usd"])
        self.assertIsNone(p4["buy_now_usd"])

        # 5) listing is newer, bid & Buy Now empty, SAME round date (even with space vs T...Z format): fallback to history
        lot_same_empty = json.loads(json.dumps(base_lot))
        lot_same_empty["listing"]["auction_start_gmt"] = "2026-12-28 15:30"
        lot_same_empty["listing"]["current_bid_usd"] = None
        lot_same_empty["listing"]["buy_now_usd"] = None
        p5 = reg.lot_effective_prices(lot_same_empty)
        self.assertEqual(p5["live_at_gmt"], "2026-12-28 15:30")
        self.assertEqual(p5["timed_at_gmt"], "2026-12-28T13:00:00Z")
        self.assertEqual(p5["current_bid_usd"], 25)
        self.assertEqual(p5["buy_now_usd"], 16975)

        # Live repo invariant: zero stale-history overrides on active lots where last_seen_at > history.last_checked_at
        live_lots = reg.load_all_lots(REPO_ROOT)
        for lid, lobj in live_lots.items():
            if lobj.get("auction_state") in reg.FINAL_AUCTION_STATES:
                continue
            hist = lobj.get("history") or {}
            lst = lobj.get("listing") or {}
            ls = reg.parse_gmt_datetime(lobj.get("last_seen_at"))
            hc = reg.parse_gmt_datetime(hist.get("last_checked_at"))
            if not (ls and hc and ls[0] > hc[0]):
                continue
            eff = reg.lot_effective_prices(lobj)
            if lst.get("auction_start_gmt"):
                self.assertEqual(eff["live_at_gmt"], lst["auction_start_gmt"], f"{lid}: stale date")
            if lst.get("current_bid_usd") is not None:
                self.assertEqual(eff["current_bid_usd"], lst["current_bid_usd"], f"{lid}: stale bid")
            if lst.get("buy_now_usd") is not None:
                self.assertEqual(eff["buy_now_usd"], lst["buy_now_usd"], f"{lid}: stale buy_now")

    def test_audit_validates_listing_seller_status_enum_and_schema_parity(self) -> None:
        import contextlib
        import io

        lot_schema = json.loads((REPO_ROOT / "schemas" / "lot.schema.json").read_text(encoding="utf-8"))
        schema_enum = lot_schema["properties"]["listing"]["properties"]["seller_status"]["enum"]
        self.assertIn(None, schema_enum)
        self.assertEqual(set(reg.SELLER_STATUSES), {v for v in schema_enum if v is not None})

        lots = reg.load_all_lots(self.tmp)
        vehicles = reg.load_all_vehicles(self.tmp)
        lot = lots["0-46141803"]
        veh = vehicles[lot["vin"]]

        for valid_st in (*reg.SELLER_STATUSES, None):
            lot["listing"]["seller_status"] = valid_st
            reg.save_lot_card(self.tmp, lot, veh)
            self.assertEqual(reg.main(["--repo-root", str(self.tmp), "audit"]), reg.EXIT_OK, f"valid={valid_st!r}")

        lot["listing"]["seller_status"] = "dealer_unknown"
        reg.save_lot_card(self.tmp, lot, veh)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = reg.main(["--repo-root", str(self.tmp), "audit"])
        self.assertEqual(rc, reg.EXIT_AUDIT_FAIL)
        audit_out = json.loads(buf.getvalue())
        self.assertTrue(
            any("listing.seller_status invalid: `dealer_unknown`" in err for err in audit_out["errors"]),
            f"Expected seller_status audit error, got: {audit_out['errors']}",
        )


if __name__ == "__main__":
    unittest.main()
