"""Unit and E2E tests for the standalone `BOARD` JSON projection (`tools/board.py`).

Zone: `board` (Claude). Covers all board buckets, signals, read-only CLI guarantees,
and projection of Core SSOT layers (`media`, `history`, `desire`, `repair`, `value`,
`staleness`, `_path`, `_notes`).
"""

from __future__ import annotations

import contextlib
import io
import json
import re
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "tools"))

import board  # noqa: E402
import registry as reg  # noqa: E402


class TestBoardProjection(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="auctioneer-board-test-"))
        shutil.copytree(REPO_ROOT / "rules", self.tmp / "rules")
        shutil.copytree(REPO_ROOT / "searches", self.tmp / "searches")
        for sf in (self.tmp / "searches").glob("*.yaml"):
            sf.write_text(
                re.sub(r"(?m)^status:\s+\S+", "status: active", sf.read_text(encoding="utf-8")),
                encoding="utf-8",
                newline="\n",
            )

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
        self.l1["_notes"] = "## Заметки\n\nOwner note for lot."
        reg.save_vehicle_card(self.tmp, self.v_q5, [self.l1])
        reg.save_lot_card(self.tmp, self.l1, self.v_q5, sibling_lots=[self.l1])
        self.board_sentinel = "# BOARD component spec sentinel\n"
        (self.tmp / "BOARD.md").write_text(self.board_sentinel, encoding="utf-8", newline="\n")

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_board_and_export_json_cli_are_strictly_readonly_and_never_touch_board_md(self) -> None:
        # Simulate stale vehicle ## Лоты table -> board MUST NEVER mutate registry/
        vpath = self.tmp / "registry" / "vehicles" / "audi-q5-2021-2024" / "WA1EAAFY0P2166632.md"
        stale_v = vpath.read_text(encoding="utf-8").replace("`upcoming`", "`stale_marker`", 1)
        vpath.write_text(stale_v, encoding="utf-8", newline="\n")

        out_json = self.tmp / "docs" / "data.json"
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = board.main([
                "--repo-root", str(self.tmp), "board",
                "--out", str(out_json), "--commit-sha", "cafebabe",
            ])
        self.assertEqual(rc, 0)
        status_out = json.loads(buf.getvalue())
        self.assertEqual(status_out["status"], "ok")
        self.assertEqual(status_out["out"], "docs/data.json")
        self.assertEqual(status_out["summary"]["lots_count"], 1)
        self.assertTrue(status_out["generated_at"])

        data = json.loads(out_json.read_text(encoding="utf-8"))
        self.assertEqual(data["schema_version"], 1)
        self.assertEqual(data["commit_sha"], "cafebabe")
        self.assertEqual(data["workflow"]["apply_decision"], "apply_decision.yml")
        self.assertEqual(data["summary"]["new_active_count"], 1)
        self.assertEqual(data["lots"][0]["board_bucket"], "new")
        self.assertEqual(data["lots"][0]["card_path"], "registry/lots/audi-q5-2021-2024/0-46141803.md")
        self.assertIn("Owner note for lot.", data["lots"][0]["notes"])
        self.assertEqual(data["vehicles"]["WA1EAAFY0P2166632"]["card_path"], "registry/vehicles/audi-q5-2021-2024/WA1EAAFY0P2166632.md")
        self.assertIn("watching", data["rules"]["allowed_decision_transitions"]["bidding"])
        self.assertNotIn("new", data["rules"]["allowed_decision_transitions"]["bidding"])

        # BOARD.md sentinel and stale vehicle file MUST be untouched!
        self.assertEqual((self.tmp / "BOARD.md").read_text(encoding="utf-8"), self.board_sentinel)
        self.assertEqual(vpath.read_text(encoding="utf-8"), stale_v)

        # `export-json` supports both stdout (when --out omitted) and `--compact --out`
        stdout_buf = io.StringIO()
        with contextlib.redirect_stdout(stdout_buf):
            rc_ex = board.main(["--repo-root", str(self.tmp), "export-json", "--compact", "--commit-sha", "abc1234"])
        self.assertEqual(rc_ex, 0)
        ex_data = json.loads(stdout_buf.getvalue())
        self.assertEqual(ex_data["commit_sha"], "abc1234")
        self.assertEqual(ex_data["summary"]["lots_count"], 1)

    def test_board_buckets_counteroffer_suspended_and_delisted(self) -> None:
        # 1) bidding + counteroffer -> bucket=bidding, counteroffer signal
        self.assertEqual(
            reg.main([
                "--repo-root", str(self.tmp), "decide",
                "--lot", "0-46141803", "--decision", "bidding",
                "--auction-state", "counteroffer", "--v-limit", "13500", "--counteroffer", "14500",
            ]),
            0,
        )
        b1 = board.build_board_json(self.tmp)
        self.assertEqual(b1["summary"]["bidding_count"], 1)
        self.assertEqual(b1["lots"][0]["board_bucket"], "bidding")
        self.assertIn("counteroffer", b1["lots"][0]["signals"])
        self.assertEqual(b1["lots"][0]["counteroffer_usd"], 14500)

        # 2) watching + suspended search -> stays in watching with search_suspended signal
        self.assertEqual(
            reg.main(["--repo-root", str(self.tmp), "decide", "--lot", "0-46141803", "--decision", "watching", "--auction-state", "not_sold"]),
            0,
        )
        q5_path = self.tmp / "searches" / "audi-q5-2021-2024.yaml"
        q5_path.write_text(
            q5_path.read_text(encoding="utf-8").replace("status: active", "status: suspended\nsuspended_reason: Pause test"),
            encoding="utf-8",
            newline="\n",
        )
        b2 = board.build_board_json(self.tmp)
        searches_by_id = {s["id"]: s for s in b2["searches"]}
        self.assertEqual(searches_by_id["audi-q5-2021-2024"]["status"], "suspended")
        self.assertEqual(b2["summary"]["watching_count"], 1)
        self.assertEqual(b2["lots"][0]["board_bucket"], "watching")
        self.assertTrue(b2["lots"][0]["search_suspended"])
        self.assertIn("search_suspended", b2["lots"][0]["signals"])

        # 3) delisted -> bucket=delisted, delisted_count=1, no legacy disappeared fields
        self.assertEqual(
            reg.main(["--repo-root", str(self.tmp), "decide", "--lot", "0-46141803", "--auction-state", "delisted"]),
            0,
        )
        b3 = board.build_board_json(self.tmp)
        self.assertIn("delisted", b3["rules"]["public_auction_states"])
        self.assertIn("delisted", b3["rules"]["final_auction_states"])
        self.assertNotIn("disappeared", b3["rules"]["public_auction_states"])
        self.assertEqual(b3["summary"]["delisted_count"], 1)
        self.assertEqual(b3["summary"]["watching_count"], 0)
        self.assertNotIn("new_disappeared_count", b3["summary"])
        self.assertEqual(b3["lots"][0]["board_bucket"], "delisted")

    def test_board_projects_history_media_repair_value_staleness_and_triage_outcomes(self) -> None:
        # Enrich Q5 lot with history.iaai_item_id, media, repair, value, and trigger staleness via owner override
        self.l1["media"] = {
            "thumb_url": "https://vis.iaai.com/resizer?imageKeys=46641536~I1&width=400&height=300",
            "thumb_fallback_url": "https://vinscan.ge/api/img/46641536.webp?w=400",
            "source": "vinscan",
            "resolved_at": "2026-12-27T00:00:00Z",
        }
        self.l1["history"] = {
            "iaai_item_id": "46641536",
            "last_checked_at": "2026-12-27T00:00:00Z",
            "sold_confirmed": False,
            "latest_status": "Upcoming",
            "sale_type": "On Approval",
            "seller_reserve_usd": 14900,
            "current_resolved": {"current_bid_usd": 5200, "seller_reserve_usd": 14900, "buy_now_usd": 16125},
            "rounds": [],
            "unresolved_conflicts": [],
            "sources": [{"id": "iaai", "name": "IAA / IAAI", "url": "https://www.iaai.com/vehicledetail/46641536~US"}],
            "coverage": {"iaai": "Data found"},
        }
        self.l1["repair"] = {
            "evaluated": True,
            "r_display": 10.0,
            "gates": [{"code": "my2021_manufacture_year_unverified", "severity": "warning", "message": "unverified"}],
            "blocking_issues": [],
            "evaluated_at": "2026-12-26T10:00:00Z",
        }
        self.l1["value"] = {
            "status": "full",
            "reference_bid_usd": 12000,
            "target_all_in_usd": 19500,
            "customs": {"manufacture_year": 2023},
            "evaluated_at": "2026-12-26T10:00:00Z",
        }
        reg.save_lot_card(self.tmp, self.l1, self.v_q5, sibling_lots=[self.l1])

        # Owner updates manufacture_year -> triggers staleness on both repair & value
        reg.apply_vehicle_facts(
            self.v_q5,
            facts={"manufacture_year": 2022, "manufacture_date_raw": "12/22"},
            source="owner", actor="owner", observed_at="2026-12-27T12:00:00Z", evidence="Updated label",
        )
        reg.save_vehicle_card(self.tmp, self.v_q5, [self.l1])

        # Also add two VW Tiguan MY2021 lots:
        #   - 0-46302653: confirmed non-target SE -> hidden_out_of_criteria, desire=None
        #   - 1-75455756: bidding + confirmed 2020 manufacture_year -> bucket=bidding, excise_over_6y signal, local WebP media
        v_se = {
            "schema_version": 3, "entity": "vehicle", "vin": "3VV2B7AX9MM033560", "line": "vw-tiguan-2021-2021",
            "vehicle": {"make": "Volkswagen", "model": "Tiguan", "year": 2021, "manufacture_year": 2021, "manufacture_date_raw": "03/21", "trim": "SE", "engine": "2.0 TSI", "body": "SUV", "drive": "AWD", "confirmed_packages": [], "window_sticker_source": None, "first_seen_at": "2026-12-22T07:06:00Z"},
            "provenance": {"trim": {"source": "triage_visual", "actor": "triage", "lot_id": "0-46302653", "verified_at": "2026-12-27T00:00:00Z", "evidence": "R17"}},
            "external_history_rounds": [],
        }
        l_se = {
            "schema_version": 3, "entity": "lot", "lot_id": "0-46302653", "vin": "3VV2B7AX9MM033560", "line": "vw-tiguan-2021-2021",
            "platform": "IAAI", "url": "https://bid.cars/en/lot/0-46302653",
            "first_seen_at": "2026-12-22T07:06:00Z", "last_seen_at": "2026-12-27T00:00:00Z", "first_snapshot": None,
            "auction_state": "upcoming", "decision": "new", "decision_reason": None, "decision_at": None, "v_limit_usd": None, "counteroffer_usd": None,
            "listing": {"mileage_k": 39, "mileage_conf": 100, "odometer_status": "Actual", "seller": "Geico", "seller_approved": True, "seller_status": "insurer", "sale_doc": "Salvage (OH)", "export_ok": True, "location": "Columbus (OH)", "damage": "Front end", "secondary_damage": "None", "secondary_checked": True, "vehicle_status": "Run and Drive", "airbags": "Intact", "keys": "Present", "est_min_usd": 7000, "est_max_usd": 10000, "auction_start_gmt": "2026-12-30 14:30", "current_bid_usd": 500, "buy_now_usd": None, "open_questions": []},
            "media": None, "history": None, "repair": None, "value": None,
        }
        v_2020 = {
            "schema_version": 3, "entity": "vehicle", "vin": "3VV4B7AX2MM155900", "line": "vw-tiguan-2021-2021",
            "vehicle": {"make": "Volkswagen", "model": "Tiguan", "year": 2021, "manufacture_year": 2020, "manufacture_date_raw": "10/20", "trim": "SE R-Line Black", "engine": "2.0 TSI", "body": "SUV", "drive": "AWD", "confirmed_packages": [], "window_sticker_source": None, "first_seen_at": "2026-12-22T07:06:00Z"},
            "provenance": {"manufacture_year": {"source": "door_sticker", "actor": "triage", "lot_id": "1-75455756", "verified_at": "2026-12-27T00:00:00Z", "evidence": "10/20"}},
            "external_history_rounds": [],
        }
        l_2020 = {
            "schema_version": 3, "entity": "lot", "lot_id": "1-75455756", "vin": "3VV4B7AX2MM155900", "line": "vw-tiguan-2021-2021",
            "platform": "Copart", "url": "https://bid.cars/en/lot/1-75455756",
            "first_seen_at": "2026-12-22T07:06:00Z", "last_seen_at": "2026-12-27T00:00:00Z", "first_snapshot": None,
            "auction_state": "upcoming", "decision": "bidding", "decision_reason": None, "decision_at": "2026-12-27T00:00:00Z", "v_limit_usd": 9000, "counteroffer_usd": None,
            "listing": {"mileage_k": 45, "mileage_conf": 100, "odometer_status": "Actual", "seller": "Geico", "seller_approved": True, "seller_status": "insurer", "sale_doc": "Salvage (OH)", "export_ok": True, "location": "Columbus (OH)", "damage": "Front end", "secondary_damage": "None", "secondary_checked": True, "vehicle_status": "Run and Drive", "airbags": "Intact", "keys": "Present", "est_min_usd": 7000, "est_max_usd": 10000, "auction_start_gmt": "2026-12-30 14:30", "current_bid_usd": 1200, "buy_now_usd": None, "open_questions": []},
            "media": {"thumb_url": "thumbs/1-75455756.webp", "thumb_fallback_url": None, "source": "local_webp", "resolved_at": "2026-12-27T00:00:00Z"},
            "history": None, "repair": None, "value": None,
        }
        reg.save_vehicle_card(self.tmp, v_se, [l_se])
        reg.save_lot_card(self.tmp, l_se, v_se, sibling_lots=[l_se])
        reg.save_vehicle_card(self.tmp, v_2020, [l_2020])
        reg.save_lot_card(self.tmp, l_2020, v_2020, sibling_lots=[l_2020])

        bundle = board.build_board_json(self.tmp, commit_sha="deadbeef")
        by_id = {x["lot_id"]: x for x in bundle["lots"]}

        # Q5 projections: iaai_item_id at root, media, repair, value, staleness
        j_q5 = by_id["0-46141803"]
        self.assertEqual(j_q5["iaai_item_id"], "46641536")
        self.assertTrue(j_q5["media"]["thumb_url"].startswith("https://vis.iaai.com/"))
        self.assertEqual(j_q5["repair"]["r_display"], 10.0)
        self.assertEqual(j_q5["value"]["target_all_in_usd"], 19500)
        self.assertEqual(j_q5["effective"]["current_bid_usd"], 5200)
        self.assertEqual(j_q5["effective"]["seller_reserve_usd"], 14900)
        self.assertEqual(len(j_q5["warnings_by_domain"]["staleness"]), 2)
        self.assertTrue(any("VALUE" in q for q in j_q5["open_questions"]))

        # Tiguan SE -> hidden_out_of_criteria, desire=None
        j_se = by_id["0-46302653"]
        self.assertEqual(j_se["board_bucket"], "hidden_out_of_criteria")
        self.assertIsNone(j_se["desire"])

        # Tiguan 2020 -> bidding, excise_over_6y signal, exact desire, local WebP media, passport warning
        j_2020 = by_id["1-75455756"]
        self.assertEqual(j_2020["board_bucket"], "bidding")
        self.assertIn("excise_over_6y", j_2020["signals"])
        self.assertEqual(j_2020["media"]["thumb_url"], "thumbs/1-75455756.webp")
        self.assertIsNotNone(j_2020["desire"])
        self.assertFalse(j_2020["desire"]["provisional"])
        self.assertTrue(any("+~$2 300" in w for w in j_2020["warnings_by_domain"]["passport"]))
        self.assertTrue(any("тройной акциз" in q for q in j_2020["open_questions"]))


if __name__ == "__main__":
    unittest.main()
