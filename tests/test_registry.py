"""Unit and E2E tests for tools/mini_yaml.py (dump_yaml) and tools/registry.py (SSOT + BOARD)."""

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


class TestRegistryLifecycleAndBoard(unittest.TestCase):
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

        # Seed one vehicle + two lots (testing relist, decision transitions, participant states, criteria narrowing)
        self.v_q5 = {
            "schema_version": 2,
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
            "external_history_rounds": [],
        }
        self.l1 = {
            "schema_version": 2,
            "entity": "lot",
            "lot_id": "0-46141803",
            "vin": "WA1EAAFY0P2166632",
            "line": "audi-q5-2021-2024",
            "platform": "IAAI",
            "url": "https://bid.cars/en/lot/0-46141803",
            "iaai_item_id": "46641536",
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
            },
            "history": None,
            "desire": {"d_raw": 95.2, "d_display": 95.2, "d_min": 95.2, "d_max": 95.2, "provisional": False, "missing": [], "components": {"trim": 96.0, "mileage": 91.5, "engine": 100.0}},
            "repair": None,
            "value": None,
            "open_questions": [],
        }
        reg.save_vehicle_card(self.tmp, self.v_q5, [self.l1])
        reg.save_lot_card(self.tmp, self.l1, self.v_q5, sibling_lots=[self.l1])
        reg.write_board(self.tmp)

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

        # Public history update must NOT downgrade `counteroffer` to `pending_result` in same round
        self.assertEqual(reg.merge_auction_state("counteroffer", "pending_result", "bidding"), "counteroffer")
        # Public history update must NOT downgrade `won` to `sold`
        self.assertEqual(reg.merge_auction_state("won", "sold", "bidding"), "won")
        # Terminal `sold` must NOT be downgraded by lagging public listings (`upcoming` / `pending_result` / `disappeared`)
        self.assertEqual(reg.merge_auction_state("sold", "upcoming", "watching"), "sold")
        self.assertEqual(reg.merge_auction_state("sold", "pending_result", "new"), "sold")
        self.assertEqual(reg.merge_auction_state("sold", "disappeared", "new"), "sold")
        # Confirmed `not_sold` is preserved on `disappeared`, but still transitions to `upcoming` if relisted
        self.assertEqual(reg.merge_auction_state("not_sold", "disappeared", "new"), "not_sold")
        self.assertEqual(reg.merge_auction_state("not_sold", "disappeared", "watching"), "not_sold")
        self.assertEqual(reg.merge_auction_state("not_sold", "upcoming", "watching"), "upcoming")
        # `pending_result` on `disappeared`: preserved for watching/bidding, moved to disappeared for new/rejected
        self.assertEqual(reg.merge_auction_state("pending_result", "disappeared", "watching"), "pending_result")
        self.assertEqual(reg.merge_auction_state("pending_result", "disappeared", "bidding"), "pending_result")
        self.assertEqual(reg.merge_auction_state("pending_result", "disappeared", "new"), "disappeared")
        self.assertEqual(reg.merge_auction_state("pending_result", "disappeared", "rejected"), "disappeared")
        # Refused -> upcoming allowed ONLY when genuinely new future round opens
        self.assertEqual(reg.merge_auction_state("refused", "not_sold", "bidding"), "refused")
        self.assertEqual(reg.merge_auction_state("refused", "upcoming", "bidding", has_new_future_round=True), "upcoming")

        # BOARD shows COUNTEROFFER banner
        board_txt = (self.tmp / "BOARD.md").read_text(encoding="utf-8")
        self.assertIn("COUNTEROFFER $14,500", board_txt)

        # Refused -> owner can move bidding -> watching (waiting for next round) or rejected
        rc_ref = reg.main(["--repo-root", str(self.tmp), "decide", "--lot", "0-46141803", "--auction-state", "refused"])
        self.assertEqual(rc_ref, 0)
        rc_back = reg.main(["--repo-root", str(self.tmp), "decide", "--lot", "0-46141803", "--decision", "watching", "--auction-state", "not_sold"])
        self.assertEqual(rc_back, 0)
        self.assertEqual(reg.load_all_lots(self.tmp)["0-46141803"]["decision"], "watching")

    def test_suspended_search_and_criteria_narrowing_preserve_watching_with_warning(self) -> None:
        # Move lot to watching, then suspend search -> watching stays on BOARD with warning!
        self.assertEqual(reg.main(["--repo-root", str(self.tmp), "decide", "--lot", "0-46141803", "--decision", "watching"]), 0)
        q5_path = self.tmp / "searches" / "audi-q5-2021-2024.yaml"
        q5_path.write_text(
            q5_path.read_text(encoding="utf-8").replace("status: active", "status: suspended\nsuspended_reason: Pause test"),
            encoding="utf-8",
            newline="\n",
        )
        reg.write_board(self.tmp)
        board = (self.tmp / "BOARD.md").read_text(encoding="utf-8")
        self.assertIn("`suspended`", board)
        self.assertIn("поиск `suspended`", board)
        self.assertIn("0-46141803", board)

    def test_audit_detects_orphan_lot(self) -> None:
        self.assertEqual(reg.main(["--repo-root", str(self.tmp), "audit"]), 0)
        # Remove vehicle card -> audit must fail with orphan error
        (self.tmp / "registry" / "vehicles" / "audi-q5-2021-2024" / "WA1EAAFY0P2166632.md").unlink()
        self.assertEqual(reg.main(["--repo-root", str(self.tmp), "audit"]), reg.EXIT_AUDIT_FAIL)

    def test_audit_validates_history_sources_and_renders_links(self) -> None:
        self.l1["history"] = {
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

    def test_export_json_and_apply_batch_atomic_validation(self) -> None:
        # 1) export-json emits full SSOT contract with rules, summary, searches, vehicles, lots
        out_json = self.tmp / "data.json"
        self.assertEqual(
            reg.main(["--repo-root", str(self.tmp), "export-json", "--out", str(out_json), "--commit-sha", "abc1234"]),
            0,
        )
        data = json.loads(out_json.read_text(encoding="utf-8"))
        self.assertEqual(data["schema_version"], 1)
        self.assertEqual(data["commit_sha"], "abc1234")
        self.assertEqual(data["workflow"]["apply_decision"], "apply_decision.yml")
        self.assertEqual(data["summary"]["lots_count"], 1)
        self.assertEqual(data["summary"]["new_active_count"], 1)
        self.assertIn("WA1EAAFY0P2166632", data["vehicles"])
        self.assertEqual(data["lots"][0]["lot_id"], "0-46141803")
        self.assertEqual(data["lots"][0]["board_bucket"], "new")
        self.assertIn("watching", data["rules"]["allowed_decision_transitions"]["bidding"])
        self.assertNotIn("new", data["rules"]["allowed_decision_transitions"]["bidding"])

        # 2) Atomic rollback: batch with valid item #1 + invalid item #2 mutates NOTHING on disk
        bad_batch = [
            {"lot_id": "0-46141803", "decision": "watching", "reason": "Looks good"},
            {"lot_id": "0-46141803", "decision": "watching", "auction_state": "counteroffer", "counteroffer_usd": 15000},
        ]
        bad_file = self.tmp / "bad_batch.json"
        bad_file.write_text(json.dumps(bad_batch), encoding="utf-8")
        self.assertEqual(reg.main(["--repo-root", str(self.tmp), "apply-batch", "--file", str(bad_file)]), reg.EXIT_ERROR)
        self.assertEqual(reg.load_all_lots(self.tmp)["0-46141803"]["decision"], "new")

        # 3) Valid batch via env var: new -> bidding + counteroffer + v_limit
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
        self.assertEqual(reg.main(["--repo-root", str(self.tmp), "audit"]), 0)

        # 4) Exit bidding+counteroffer -> watching+not_sold with v_limit reset (0 -> null) & auto-cleared counteroffer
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

        # 5) Re-export JSON reflects updated bucket & counts
        self.assertEqual(reg.main(["--repo-root", str(self.tmp), "export-json", "--out", str(out_json)]), 0)
        data2 = json.loads(out_json.read_text(encoding="utf-8"))
        self.assertEqual(data2["summary"]["watching_count"], 1)
        self.assertEqual(data2["summary"]["new_active_count"], 0)
        self.assertEqual(data2["lots"][0]["board_bucket"], "watching")

        # 6) counteroffer_usd strictly rejected unless decision=bidding AND auction_state=counteroffer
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


if __name__ == "__main__":
    unittest.main()
