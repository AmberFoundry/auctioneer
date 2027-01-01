import json
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "tools"))

import history  # noqa: E402


class TestParsingAndTimezones(unittest.TestCase):
    def test_parse_usd_separates_zero_from_null(self) -> None:
        self.assertEqual(history.parse_usd(0), (0, "explicit_zero"))
        self.assertEqual(history.parse_usd("$0"), (0, "explicit_zero"))
        self.assertEqual(history.parse_usd("No bids yet"), (0, "explicit_zero"))
        self.assertEqual(history.parse_usd("$10,275"), (10275, "amount"))
        self.assertEqual(history.parse_usd("9 899 USD"), (9899, "amount"))
        self.assertEqual(history.parse_usd(""), (None, "missing"))
        self.assertEqual(history.parse_usd("---"), (None, "missing"))
        self.assertEqual(history.parse_usd(None), (None, "missing"))

    def test_parse_event_datetime_timezones_and_unlabeled_cet_guard(self) -> None:
        ref = datetime(2026, 12, 23, 8, 55, tzinfo=timezone.utc)
        # Copart explicit GMT+4
        dt_copart = history.parse_event_datetime("Tue. Dec 29, 2026 10:00 PM GMT+4", None, ref)
        self.assertEqual(dt_copart["gmt_iso"], "2026-12-29T18:00:00Z")
        self.assertTrue(dt_copart["tz_confirmed"])

        # IAAI explicit CST (-6)
        dt_iaai = history.parse_event_datetime("Thu Dec 24, 8:30am (CST)", None, ref)
        self.assertEqual(dt_iaai["gmt_iso"], "2026-12-24T14:30:00Z")
        self.assertTrue(dt_iaai["tz_confirmed"])

        # Date-only must NOT invent time
        dt_date = history.parse_event_datetime("Dec 24, 2026", None, ref)
        self.assertEqual(dt_date["date_iso"], "2026-12-24")
        self.assertIsNone(dt_date["gmt_iso"])
        self.assertFalse(dt_date["has_time"])

        # AtlanticMOTO unlabeled CET guard strips untrusted clock time
        dt_atl = history.parse_event_datetime("29.12.2026, 19:00", None, ref, unlabeled_tz_untrusted=True)
        self.assertEqual(dt_atl["date_iso"], "2026-12-29")
        self.assertIsNone(dt_atl["gmt_iso"])
        self.assertFalse(dt_atl["tz_confirmed"])

    def test_countdown_no_negatives(self) -> None:
        obs = datetime(2026, 12, 23, 9, 0, tzinfo=timezone.utc)
        fut = history.format_human_time_and_countdown("2026-12-24T14:30:00Z", "2026-12-24", obs)
        self.assertEqual(fut["countdown"], "1d 5h 30m")
        self.assertIn("Asia/Tbilisi", fut["local"])
        past = history.format_human_time_and_countdown("2026-12-22T18:00:00Z", "2026-12-22", obs)
        self.assertEqual(past["countdown"], "прошло")
        self.assertTrue(past["is_past"])
        unk = history.format_human_time_and_countdown(None, "2026-12-24", obs)
        self.assertEqual(unk["countdown"], "TBD")

    def test_parse_bid_rider_ignores_copart_iaai_footer(self) -> None:
        html_copart = (
            "<html><title>2022 Audi Q5 VIN WA1GAAFY3N2021106 — історія торгів Copart / IAAI</title>"
            "<body><p>Зараз авто виставлене на Copart, лот #75017176, торги 29.12.2026, Buy Now $9 899. "
            "Продавець: Страхова · Bristol West Insurance.</p>"
            "<footer>Дані оновлено 23.12.2026. Джерело — аукціони Copart та IAAI.</footer></body></html>"
        )
        rec = history._parse_bid_rider("WA1GAAFY3N2021106", html_copart, "https://bid-rider.com/vin/WA1GAAFY3N2021106", "2026-12-23T11:48:26Z")
        self.assertEqual(rec["auction"], "Copart")
        self.assertEqual(rec["lot_id"], "1-75017176")
        self.assertEqual(rec["current"]["buy_now_usd"], 9899)
        self.assertIsNone(rec["current"]["current_bid_usd"])

        html_en = (
            "<html><title>2023 Audi Q5 VIN WA1EAAFY0P2166632 — Copart / IAAI sale history</title>"
            "<body><p>The car is currently listed on IAAI, lot #46141803, auction 29.12.2026, Buy Now $16 125. "
            "Seller: Insurance · Progressive.</p>"
            "<footer>Updated 25.12.2026. Source: Copart and IAAI auctions.</footer></body></html>"
        )
        rec_en = history._parse_bid_rider("WA1EAAFY0P2166632", html_en, "https://bid-rider.com/en/vin/WA1EAAFY0P2166632", "2026-12-25T16:00:00Z")
        self.assertEqual(rec_en["auction"], "IAAI")
        self.assertEqual(rec_en["lot_id"], "0-46141803")
        self.assertEqual(rec_en["current"]["buy_now_usd"], 16125)
        self.assertEqual(rec_en["current"]["live_at_raw"], "29.12.2026")
        self.assertEqual(rec_en["current"]["seller"], "Insurance · Progressive")
        self.assertEqual(rec_en["page_updated_at_raw"], "25.12.2026")
        self.assertEqual(history.normalize_sale_type("No reserve"), "Pure Sale")
        self.assertEqual(history.normalize_sale_type("Pure sale"), "Pure Sale")
        self.assertEqual(history.normalize_sale_type("Minimum bid: Seller reserve not yet met"), "On Minimum Bid")


class TestVerificationAndGuards(unittest.TestCase):
    def setUp(self) -> None:
        self.registry = history.load_source_registry(REPO_ROOT)
        self.smap = history.source_map(self.registry)
        self.policy = self.registry["verification_policy"]

    def test_registry_has_all_33_sources(self) -> None:
        self.assertEqual(len(self.registry["sources"]), 33)
        self.assertEqual(len(self.smap), 33)

    def test_verification_rules_primary_vs_independent_vs_by_source_vs_conflict(self) -> None:
        # 1) Primary confirms alone
        r1 = history.resolve_metric([
            {"source": "copart", "value": 9899, "effective_weight": 1.0, "feed_group": "primary_copart"},
        ], self.policy)
        self.assertEqual(r1["verification"], "Подтверждено")
        self.assertEqual(r1["value"], 9899)

        # 2) Two distinct independent feed_groups >= 0.70 confirm
        r2 = history.resolve_metric([
            {"source": "bidcars", "value": 25, "effective_weight": 0.85, "feed_group": "agg_bidcars"},
            {"source": "vinscan", "value": 25, "effective_weight": 0.80, "feed_group": "agg_vinscan"},
        ], self.policy)
        self.assertEqual(r2["verification"], "Подтверждено")

        # 3) Two aggregators with unknown feed_group stay "По источнику"
        r3 = history.resolve_metric([
            {"source": "cleaned_vin", "value": 8425, "effective_weight": 0.75, "feed_group": "unknown"},
            {"source": "bid_rider", "value": 8425, "effective_weight": 0.70, "feed_group": "unknown"},
        ], self.policy)
        self.assertEqual(r3["verification"], "По источнику")

        # 4) Two >= 0.50 sources disagree -> Конфликт preserving both values
        r4 = history.resolve_metric([
            {"source": "finalbid", "value": 13399, "effective_weight": 0.80, "feed_group": "agg_finalbid"},
            {"source": "statvin", "value": 14399, "effective_weight": 0.80, "feed_group": "agg_statvin"},
        ], self.policy)
        self.assertEqual(r4["verification"], "Конфликт")
        self.assertIsNone(r4["value"])
        self.assertEqual({c["value"] for c in r4["conflicts"]}, {13399, 14399})

        # 5) Low-weight outlier (< 0.30) does NOT create false conflict against confirmed value
        r5 = history.resolve_metric([
            {"source": "copart", "value": 0, "effective_weight": 1.0, "feed_group": "primary_copart"},
            {"source": "bidcars", "value": 0, "effective_weight": 0.85, "feed_group": "agg_bidcars"},
            {"source": "usauto", "value": 6000, "effective_weight": 0.15, "feed_group": "unknown"},
        ], self.policy)
        self.assertEqual(r5["verification"], "Подтверждено")
        self.assertEqual(r5["value"], 0)
        self.assertEqual(len(r5["outliers"]), 1)
        self.assertEqual(r5["outliers"][0]["source"], "usauto")

        # 6) Primary Copart (1.00) overrides lagging Bid Rider (0.55 < primary_conflict_block_weight 0.60)
        r6 = history.resolve_metric([
            {"source": "copart", "value": 6700, "effective_weight": 1.0, "feed_group": "primary_copart"},
            {"source": "bid_rider", "value": 5600, "effective_weight": 0.55, "feed_group": "unknown"},
        ], self.policy)
        self.assertEqual(r6["verification"], "Подтверждено")
        self.assertEqual(r6["value"], 6700)

    def test_vinscan_reserve_conflates_buy_now_guard_and_finalbid_separate_reserve(self) -> None:
        obs_dt = datetime(2026, 12, 23, 9, 0, tzinfo=timezone.utc)
        metrics_acc = history.defaultdict(lambda: history.defaultdict(int))

        # Real Copart 1-75017176 scenario: VinScan labels Buy Now $9,899 as Seller reserve,
        # while Copart says Minimum bid (undisclosed), FinalBid says Buy Now $9,899 (no reserve).
        q5_records = [
            {
                "vin": "WA1GAAFY3N2021106",
                "auction": "Copart",
                "lot_id": "1-75017176",
                "source": "copart",
                "coverage": "Data found",
                "current": {
                    "status": "Upcoming",
                    "sale_type": "Minimum bid: Seller reserve not yet met",
                    "current_bid_usd": "$0",
                    "buy_now_usd": "$9,899",
                    "live_at_raw": "Tue. Dec 29, 2026 10:00 PM GMT+4",
                },
                "rounds": [],
            },
            {
                "vin": "WA1GAAFY3N2021106",
                "auction": "Copart",
                "lot_id": "1-75017176",
                "source": "finalbid",
                "coverage": "Data found",
                "current": {
                    "status": "Upcoming",
                    "sale_type": "Minimum bid",
                    "current_bid_usd": "$0",
                    "buy_now_usd": "$9,899",
                    "seller_reserve_usd": None,
                    "live_at_raw": "Dec 29, 2026",
                },
                "rounds": [
                    {"event_at_raw": "Dec 22, 2026", "lot_id": "75017176", "result": "Not Sold"},
                ],
            },
            {
                "vin": "WA1GAAFY3N2021106",
                "auction": "Copart",
                "lot_id": "1-75017176",
                "source": "vinscan",
                "coverage": "Data found",
                "current": {
                    "status": "Upcoming",
                    "current_bid_usd": "No bids yet",
                    "seller_reserve_usd": "9,899 USD",
                    "buy_now_usd": None,
                    "live_at_raw": "Dec 29, 2026",
                },
                "rounds": [
                    {"event_at_raw": "Dec 22, 2026", "lot_id": "75017176", "bid_amount_usd": "7,900 USD", "bid_type": "Final Bid", "result": "On Approval"},
                ],
            },
            {
                "vin": "WA1GAAFY3N2021106",
                "auction": "Copart",
                "lot_id": "1-75017176",
                "source": "usauto",
                "coverage": "Data found",
                "current": {
                    "status": "Upcoming",
                    "current_bid_usd": "$6,000",
                    "live_at_raw": "Dec 29, 2026",
                },
                "rounds": [],
            },
            {
                "vin": "WA1GAAFY3N2021106",
                "auction": "Copart",
                "lot_id": "1-75017176",
                "source": "statvin",
                "coverage": "Unavailable (env)",
                "reason": "ERR_NAME_NOT_RESOLVED on local IP",
            },
        ]
        rep = history._build_vehicle_report(
            "WA1GAAFY3N2021106",
            q5_records,
            {"lot_id": "1-75017176", "auction": "Copart", "vin": "WA1GAAFY3N2021106"},
            None,
            self.registry,
            self.smap,
            obs_dt,
            4,
            "Asia/Tbilisi",
            metrics_acc,
        )
        # Guard must block VinScan $9,899 from confirming Seller Reserve!
        self.assertIsNone(rep["fields"]["seller_reserve"]["value"])
        self.assertEqual(rep["fields"]["seller_reserve"]["verification"], "Не установлено")
        self.assertIn("On Minimum Bid", rep["reserve_display"])
        self.assertTrue(any("reserve_conflates_buy_now" in n for n in rep["guard_notes"]))
        # Current bid must be confirmed $0 (USAuto $6,000 treated as outlier, NOT conflict)
        self.assertEqual(rep["fields"]["current_bid"]["value"], 0)
        self.assertEqual(rep["fields"]["current_bid"]["verification"], "Подтверждено")
        self.assertEqual(metrics_acc["usauto"]["outliers"], 1)
        # Stat.vin env_unavailable tracked separately without quality penalty
        self.assertEqual(metrics_acc["statvin"]["env_unavailable"], 1)
        self.assertEqual(metrics_acc["statvin"]["outliers"], 0)
        # Buy Now confirmed $9,899, live_at normalized to 18:00 GMT
        self.assertEqual(rep["fields"]["buy_now"]["value"], 9899)
        self.assertEqual(rep["fields"]["buy_now"]["verification"], "Подтверждено")
        self.assertEqual(rep["fields"]["live"]["value"], "2026-12-29T18:00:00Z")
        self.assertFalse(rep["sold_confirmed"])

        # Real Copart 1-78334576 scenario: Buy Now is ABSENT, so VinScan $12,259 is NOT blocked by guard
        # and resolves as "По источнику" (0.80) pre-auction, and "Подтверждено" once Copart Seller Minimum confirms!
        q5_nobn_records = [
            {
                "vin": "WA1BAAFY1M2137977",
                "auction": "Copart",
                "lot_id": "1-78334576",
                "source": "vinscan",
                "coverage": "Data found",
                "current": {"status": "Upcoming", "current_bid_usd": 2400, "seller_reserve_usd": 12259, "buy_now_usd": None},
                "rounds": [],
            },
        ]
        rep_pre = history._build_vehicle_report(
            "WA1BAAFY1M2137977", q5_nobn_records, {"lot_id": "1-78334576", "auction": "Copart", "vin": "WA1BAAFY1M2137977"},
            None, self.registry, self.smap, obs_dt, 4, "Asia/Tbilisi", metrics_acc,
        )
        self.assertEqual(rep_pre["fields"]["seller_reserve"]["value"], 12259)
        self.assertEqual(rep_pre["fields"]["seller_reserve"]["verification"], "По источнику")
        self.assertEqual(rep_pre["guard_notes"], [])


class TestEndToEndPipelineAndLifecycle(unittest.TestCase):
    def _init_temp_repo(self) -> Path:
        td = Path(tempfile.mkdtemp(prefix="auctioneer_hist_test_"))
        shutil.copytree(REPO_ROOT / "rules", td / "rules")
        shutil.copytree(REPO_ROOT / "searches", td / "searches")
        for sf in (td / "searches").glob("*.yaml"):
            sf.write_text(
                re.sub(r"(?m)^status:\s+\S+", "status: active", sf.read_text(encoding="utf-8")),
                encoding="utf-8",
                newline="\n",
            )
        (td / "state").mkdir()

        import registry as reg  # noqa: WPS433

        # Lot 1: Q5 watching (tests priority 0 and participant state overwrite protection!)
        v1 = {
            "schema_version": 3, "entity": "vehicle", "vin": "WA1GAAFY3N2021106", "line": "audi-q5-2021-2024",
            "vehicle": {"make": "Audi", "model": "Q5", "year": 2022, "manufacture_year": 2022, "manufacture_date_raw": None, "trim": "Premium", "engine": "45 TFSI", "body": "SUV", "drive": "AWD", "confirmed_packages": [], "window_sticker_source": None, "first_seen_at": "2026-12-22T07:06:00Z"},
            "provenance": {
                "manufacture_year": {"source": "door_sticker", "actor": "triage", "lot_id": "1-75017176", "verified_at": "2026-12-22T07:06:00Z", "evidence": "B-pillar 2022"},
            },
            "external_history_rounds": [],
        }
        l1 = {
            "schema_version": 3, "entity": "lot", "lot_id": "1-75017176", "vin": "WA1GAAFY3N2021106", "line": "audi-q5-2021-2024",
            "platform": "Copart", "url": "https://bid.cars/en/lot/1-75017176",
            "first_seen_at": "2026-12-22T07:06:00Z", "last_seen_at": "2026-12-23T06:46:00Z", "first_snapshot": None,
            "auction_state": "upcoming", "decision": "watching", "decision_reason": None, "decision_at": None,
            "v_limit_usd": None, "counteroffer_usd": None,
            "listing": {"mileage_k": 72, "mileage_conf": 2, "odometer_status": "Actual", "seller": "Bristol West", "seller_approved": True, "seller_status": "insurer", "sale_doc": "SC (MO)", "export_ok": True, "location": "St. Louis (MO)", "damage": "Front end", "secondary_damage": None, "secondary_checked": True, "vehicle_status": "Run and Drive", "airbags": "Intact", "keys": "Present", "est_min_usd": 8540, "est_max_usd": 12560, "auction_start_gmt": "2026-12-29 18:00", "current_bid_usd": 0, "buy_now_usd": 9899, "open_questions": []},
            "media": None, "history": None, "repair": None, "value": None,
        }
        # Lot 2: Q3 new (priority 2, will flip to sold on recheck)
        v2 = {
            "schema_version": 3, "entity": "vehicle", "vin": "WA1DECF31M1127887", "line": "audi-q3-2021-2024",
            "vehicle": {"make": "Audi", "model": "Q3", "year": 2021, "manufacture_year": None, "manufacture_date_raw": None, "trim": "Premium", "engine": "45 TFSI", "body": "SUV", "drive": "AWD", "confirmed_packages": [], "window_sticker_source": None, "first_seen_at": "2026-12-22T07:06:00Z"},
            "provenance": {},
            "external_history_rounds": [],
        }
        l2 = {
            "schema_version": 3, "entity": "lot", "lot_id": "0-41966163", "vin": "WA1DECF31M1127887", "line": "audi-q3-2021-2024",
            "platform": "IAAI", "url": "https://bid.cars/en/lot/0-41966163",
            "first_seen_at": "2026-12-22T07:06:00Z", "last_seen_at": "2026-12-23T06:44:00Z", "first_snapshot": None,
            "auction_state": "upcoming", "decision": "new", "decision_reason": None, "decision_at": None,
            "v_limit_usd": None, "counteroffer_usd": None,
            "listing": {"mileage_k": 52, "mileage_conf": 100, "odometer_status": "Actual", "seller": "Progressive", "seller_approved": True, "seller_status": "insurer", "sale_doc": "Rebuildable (FL)", "export_ok": True, "location": "Tampa North (FL)", "damage": "Left front", "secondary_damage": None, "secondary_checked": True, "vehicle_status": "Run and Drive", "airbags": "Intact", "keys": "Present", "est_min_usd": 6910, "est_max_usd": 11820, "auction_start_gmt": "2026-12-24 14:30", "current_bid_usd": 25, "buy_now_usd": 10275, "open_questions": []},
            "media": None, "history": None, "repair": None, "value": None,
        }
        reg.save_vehicle_card(td, v1, [l1])
        reg.save_lot_card(td, l1, v1, sibling_lots=[l1])
        reg.save_vehicle_card(td, v2, [l2])
        reg.save_lot_card(td, l2, v2, sibling_lots=[l2])
        return td

    def test_plan_build_diff_publish_ssot_and_participant_state_protection(self) -> None:
        import registry as reg  # noqa: WPS433

        td = self._init_temp_repo()
        try:
            # 1) Plan prioritizes watching (1-75017176) ahead of new (0-41966163)
            plan_path = td / "plan.json"
            self.assertEqual(history.main(["--repo-root", str(td), "plan", "--env", "local_browser", "--out", str(plan_path)]), 0)
            plan = json.loads(plan_path.read_text(encoding="utf-8"))
            self.assertEqual(plan["selected_count"], 2)
            self.assertEqual(plan["selected_lots"][0]["lot_id"], "1-75017176")
            self.assertEqual(plan["selected_lots"][1]["lot_id"], "0-41966163")

            # 2) Baseline build using compact TSV (including an external archival round for old lot 0-11111111!)
            tsv1 = td / "raw1.tsv"
            tsv1.write_text(
                "# observed_at=2026-12-23T09:00:00Z env=local_browser\n"
                "record_type\tvin\tauction\tlot_id\tsource\tsource_url\tcoverage\tevent_type\tevent_at_raw\tsource_timezone\tsale_type\tstatus_or_result\tcurrent_bid_usd\tbuy_now_usd\tseller_reserve_usd\tbid_amount_usd\tbid_type\tiaai_item_id\tevidence\treason\n"
                "current\tWA1GAAFY3N2021106\tCopart\t1-75017176\tcopart\thttps://www.copart.com/lot/75017176\tData found\tLive\tTue. Dec 29, 2026 10:00 PM GMT+4\t\tMinimum bid\tUpcoming\t$0\t$9,899\t\t\t\t\tCopart live\t\n"
                "current\tWA1DECF31M1127887\tIAAI\t0-41966163\tfinalbid\thttps://finalbid.vin/en/audi/q3/2021/41966163-WA1DECF31M1127887\tData found\tLive\tDec 24, 2026\t\tOn approval\tUpcoming\t$25\t$10,275\t$10,275\t\t\t42457596\tFinalBid live\t\n"
                "round\tWA1DECF31M1127887\tIAAI\t0-41966163\tbidcars\thttps://bid.cars/en/lot/0-41966163\tData found\tAuction\t2026-12-17\t\t\tNot Sold\t\t\t\t$8,425\tFinal Bid\t\tBidCars history\t\n"
                "round\tWA1DECF31M1127887\tIAAI\t0-11111111\tlesniewski\thttps://lesniewskiauction.com/en/vin/WA1DECF31M1127887\tData found\tAuction\t2026-10-01\t\t\tNot Sold\t\t\t\t$7,000\tLast Pre-bid\t\tOld lot archive\t\n",
                encoding="utf-8",
                newline="\n",
            )
            rep1_path = td / "rep1.json"
            self.assertEqual(history.main(["--repo-root", str(td), "build", "--raw", str(tsv1), "--write-state", "--out", str(rep1_path)]), 0)
            self.assertEqual(history.main(["--repo-root", str(td), "publish", "--report", str(rep1_path)]), 0)

            lots_after_1 = reg.load_all_lots(td)
            vehs_after_1 = reg.load_all_vehicles(td)
            self.assertNotIn("iaai_item_id", lots_after_1["0-41966163"])
            self.assertEqual(lots_after_1["0-41966163"]["history"]["iaai_item_id"], "42457596")
            self.assertEqual(len(lots_after_1["0-41966163"]["history"]["rounds"]), 1)
            # External archival round for 0-11111111 routed to Vehicle card (NOT cluttering registry/lots/)!
            self.assertEqual(len(vehs_after_1["WA1DECF31M1127887"]["external_history_rounds"]), 1)
            self.assertEqual(vehs_after_1["WA1DECF31M1127887"]["external_history_rounds"][0]["lot_id"], "0-11111111")

            # Owner marks 1-75017176 as bidding + won; next public "Sold" MUST NOT downgrade won -> sold!
            self.assertEqual(reg.main(["--repo-root", str(td), "decide", "--lot", "1-75017176", "--decision", "bidding", "--auction-state", "won"]), 0)

            # 3) Recheck: both report Sold publicly -> Q5 stays `won`, Q3 flips to `sold` (preserving decision=`new`)
            raw2 = td / "raw2.json"
            raw2.write_text(json.dumps({
                "schema_version": 1, "observed_at": "2026-12-24T18:00:00Z", "env": "local_browser",
                "records": [
                    {"vin": "WA1GAAFY3N2021106", "auction": "Copart", "lot_id": "1-75017176", "source": "copart", "coverage": "Data found", "current": {"status": "Sold", "current_bid_usd": 9200}, "rounds": []},
                    {"vin": "WA1DECF31M1127887", "auction": "IAAI", "lot_id": "0-41966163", "source": "finalbid", "coverage": "Data found", "current": {"status": "Sold", "current_bid_usd": 9600}, "rounds": [{"event_at_raw": "2026-12-24", "lot_id": "0-41966163", "bid_amount_usd": 9600, "bid_type": "Sold Price", "result": "Sold"}]},
                    {"vin": "WA1DECF31M1127887", "auction": "IAAI", "lot_id": "0-41966163", "source": "bidcars", "coverage": "Data found", "current": {"status": "Sold", "current_bid_usd": 9600}, "rounds": [{"event_at_raw": "2026-12-24", "lot_id": "0-41966163", "bid_amount_usd": 9600, "bid_type": "Final Bid", "result": "Sold"}]},
                ],
            }), encoding="utf-8", newline="\n")

            rep2_path = td / "rep2.json"
            self.assertEqual(history.main(["--repo-root", str(td), "build", "--raw", str(raw2), "--out", str(rep2_path)]), 0)
            rep2 = json.loads(rep2_path.read_text(encoding="utf-8"))
            v_q5_2 = next(v for v in rep2["vehicles"] if v["lot_id"] == "1-75017176")
            self.assertFalse(v_q5_2["is_baseline"])
            self.assertTrue(any(c["field"] == "current_bid_usd" and c["to"] == 9200 for c in v_q5_2["changes"]))

            self.assertEqual(history.main(["--repo-root", str(td), "publish", "--report", str(rep2_path)]), 0)
            lots_after_2 = reg.load_all_lots(td)
            self.assertEqual(lots_after_2["1-75017176"]["auction_state"], "won")  # protected!
            self.assertEqual(lots_after_2["1-75017176"]["decision"], "bidding")  # untouched!
            self.assertEqual(lots_after_2["0-41966163"]["auction_state"], "sold")
            self.assertEqual(lots_after_2["0-41966163"]["decision"], "new")  # untouched!

            # 4) Next plan excludes both final lots (won & sold), unless passed via --lots
            plan2_path = td / "plan2.json"
            self.assertEqual(history.main(["--repo-root", str(td), "plan", "--out", str(plan2_path)]), 0)
            self.assertEqual(json.loads(plan2_path.read_text(encoding="utf-8"))["selected_count"], 0)
            plan3_path = td / "plan3.json"
            self.assertEqual(history.main(["--repo-root", str(td), "plan", "--lots", "0-41966163", "--out", str(plan3_path)]), 0)
            self.assertEqual(json.loads(plan3_path.read_text(encoding="utf-8"))["selected_count"], 1)
        finally:
            shutil.rmtree(td, ignore_errors=True)

    def test_plan_includes_all_non_rejected_non_final_lots_independently_of_searches(self) -> None:
        import registry as reg  # noqa: WPS433

        td = self._init_temp_repo()
        try:
            # 1) Suspend audi-q3-2021-2024 AND narrow audi-q5-2021-2024 criteria to year [2024, 2024]:
            #    BOTH existing lots (including `new` Q3 on suspended search & 2022 Q5 out of narrowed criteria)
            #    MUST still be included in history.py plan by default!
            q3_sf = td / "searches" / "audi-q3-2021-2024.yaml"
            q3_sf.write_text(
                re.sub(r"(?m)^status:\s+\S+", "status: suspended", q3_sf.read_text(encoding="utf-8")),
                encoding="utf-8",
                newline="\n",
            )
            q5_sf = td / "searches" / "audi-q5-2021-2024.yaml"
            q5_sf.write_text(
                re.sub(r"(?m)^  year:.*$", "  year: [2024, 2024]", q5_sf.read_text(encoding="utf-8")),
                encoding="utf-8",
                newline="\n",
            )

            # Also add a manually added `new` lot on a custom line with NO searches/*.yaml at all,
            # plus a `rejected` lot and a `delisted` lot (both MUST be skipped by default).
            manual_seed = [
                ("WA1ZZZFY0M2000001", "0-99000001", "custom-manual-line", "new", "upcoming"),
                ("WA1ZZZFY0M2000002", "0-99000002", "audi-q5-2021-2024", "rejected", "upcoming"),
                ("WA1ZZZFY0M2000003", "0-99000003", "audi-q5-2021-2024", "new", "delisted"),
            ]
            for vin, lid, line, dec, astate in manual_seed:
                v = {
                    "schema_version": 3, "entity": "vehicle", "vin": vin, "line": line,
                    "vehicle": {"make": "Audi", "model": "Q5", "year": 2021, "manufacture_year": None, "manufacture_date_raw": None, "trim": "Premium", "engine": "45 TFSI", "body": "SUV", "drive": "AWD", "confirmed_packages": [], "window_sticker_source": None, "first_seen_at": "2026-12-22T07:06:00Z"},
                    "provenance": {}, "external_history_rounds": [],
                }
                l = {
                    "schema_version": 3, "entity": "lot", "lot_id": lid, "vin": vin, "line": line,
                    "platform": "IAAI", "url": f"https://bid.cars/en/lot/{lid}",
                    "first_seen_at": "2026-12-22T07:06:00Z", "last_seen_at": "2026-12-23T06:46:00Z", "first_snapshot": None,
                    "auction_state": astate, "decision": dec, "decision_reason": None, "decision_at": None,
                    "v_limit_usd": None, "counteroffer_usd": None,
                    "listing": {"mileage_k": 40, "mileage_conf": 100, "odometer_status": "Actual", "seller": "Progressive", "seller_approved": True, "seller_status": "insurer", "sale_doc": "Salvage (OH)", "export_ok": True, "location": "Columbus (OH)", "damage": "Front end", "secondary_damage": None, "secondary_checked": True, "vehicle_status": "Run and Drive", "airbags": "Intact", "keys": "Present", "est_min_usd": 8000, "est_max_usd": 12000, "auction_start_gmt": "2026-12-30 15:00", "current_bid_usd": 0, "buy_now_usd": None, "open_questions": []},
                    "media": None, "history": None, "repair": None, "value": None,
                }
                reg.save_vehicle_card(td, v, [l])
                reg.save_lot_card(td, l, v, sibling_lots=[l])

            plan_path = td / "plan_indep.json"
            self.assertEqual(history.main(["--repo-root", str(td), "plan", "--now", "2026-12-23T12:00:00Z", "--out", str(plan_path)]), 0)
            plan = json.loads(plan_path.read_text(encoding="utf-8"))
            selected_ids = [x["lot_id"] for x in plan["selected_lots"]]
            self.assertEqual(sorted(selected_ids), ["0-41966163", "0-99000001", "1-75017176"])
            self.assertNotIn("0-99000002", selected_ids)  # rejected skipped
            self.assertNotIn("0-99000003", selected_ids)  # delisted (FINAL) skipped
            for item in plan["selected_lots"]:
                self.assertNotIn("matches_active_search", item)

            # --search filters strictly by lot.line even when no searches/<line>.yaml exists
            plan_custom = td / "plan_custom.json"
            self.assertEqual(history.main(["--repo-root", str(td), "plan", "--search", "custom-manual-line", "--out", str(plan_custom)]), 0)
            self.assertEqual([x["lot_id"] for x in json.loads(plan_custom.read_text(encoding="utf-8"))["selected_lots"]], ["0-99000001"])
        finally:
            shutil.rmtree(td, ignore_errors=True)

    def test_plan_prioritizes_overdue_stale_listing_and_pending_result_within_decision_group(self) -> None:
        import registry as reg  # noqa: WPS433

        td = self._init_temp_repo()
        try:
            # All 4 lots on audi-q3-2021-2024 with decision="new" (plus watching 1-75017176 on Q5):
            # - 0-41966163 (existing): last_seen 2026-12-23T06:44Z (fresh? no -> will be stale vs 2026-12-25T10:00Z!)
            # Let's explicitly control timestamps across 4 Q3 `new` lots at now=2026-12-25T12:00:00Z:
            #   A) 0-41966163: auction_start 2026-12-24 14:30 (< now) -> is_overdue=True
            #   B) 0-50000001: auction_start 2026-12-29 14:30 (> now), last_seen 2026-12-24T08:00Z (>1h behind line latest 2026-12-25T10:00Z) -> is_stale_listing=True
            #   C) 0-50000002: auction_start 2026-12-26 14:30 (> now, earlier than B!), last_seen 2026-12-25T10:00Z (fresh) -> needs_lifecycle_check=False
            #   D) 0-50000003: auction_state=pending_result, auction_start 2026-12-30 14:30, fresh last_seen -> needs_lifecycle_check=True
            extra = [
                ("WA1DECF32M1127888", "0-50000001", "upcoming", "2026-12-24T08:00:00Z", "2026-12-29 14:30"),
                ("WA1DECF34M1127889", "0-50000002", "upcoming", "2026-12-25T10:00:00Z", "2026-12-26 14:30"),
                ("WA1DECF30M1127890", "0-50000003", "pending_result", "2026-12-25T10:00:00Z", "2026-12-30 14:30"),
            ]
            for vin, lid, astate, last_seen, astart in extra:
                v = {
                    "schema_version": 3, "entity": "vehicle", "vin": vin, "line": "audi-q3-2021-2024",
                    "vehicle": {"make": "Audi", "model": "Q3", "year": 2021, "manufacture_year": None, "manufacture_date_raw": None, "trim": "Premium", "engine": "45 TFSI", "body": "SUV", "drive": "AWD", "confirmed_packages": [], "window_sticker_source": None, "first_seen_at": "2026-12-22T07:06:00Z"},
                    "provenance": {}, "external_history_rounds": [],
                }
                l = {
                    "schema_version": 3, "entity": "lot", "lot_id": lid, "vin": vin, "line": "audi-q3-2021-2024",
                    "platform": "IAAI", "url": f"https://bid.cars/en/lot/{lid}",
                    "first_seen_at": "2026-12-22T07:06:00Z", "last_seen_at": last_seen, "first_snapshot": None,
                    "auction_state": astate, "decision": "new", "decision_reason": None, "decision_at": None,
                    "v_limit_usd": None, "counteroffer_usd": None,
                    "listing": {"mileage_k": 35, "mileage_conf": 100, "odometer_status": "Actual", "seller": "Progressive", "seller_approved": True, "seller_status": "insurer", "sale_doc": "Salvage (FL)", "export_ok": True, "location": "Tampa (FL)", "damage": "Front end", "secondary_damage": None, "secondary_checked": True, "vehicle_status": "Run and Drive", "airbags": "Intact", "keys": "Present", "est_min_usd": 7000, "est_max_usd": 11000, "auction_start_gmt": astart, "current_bid_usd": 100, "buy_now_usd": None, "open_questions": []},
                    "media": None, "history": None, "repair": None, "value": None,
                }
                reg.save_vehicle_card(td, v, [l])
                reg.save_lot_card(td, l, v, sibling_lots=[l])

            plan_path = td / "plan_prio.json"
            self.assertEqual(
                history.main(["--repo-root", str(td), "plan", "--now", "2026-12-25T12:00:00Z", "--out", str(plan_path)]),
                0,
            )
            plan = json.loads(plan_path.read_text(encoding="utf-8"))
            order = [x["lot_id"] for x in plan["selected_lots"]]
            by_id = {x["lot_id"]: x for x in plan["selected_lots"]}

            # 1-75017176 (watching) comes first across decision groups;
            # within `new`, all 3 lifecycle-check lots come BEFORE fresh future 0-50000002 (even though 0-50000002 has earlier auction date!)
            self.assertEqual(order, ["1-75017176", "0-41966163", "0-50000001", "0-50000003", "0-50000002"])
            self.assertTrue(by_id["0-41966163"]["is_overdue"])
            self.assertTrue(by_id["0-41966163"]["needs_lifecycle_check"])
            self.assertTrue(by_id["0-41966163"]["needs_escalation"])

            self.assertFalse(by_id["0-50000001"]["is_overdue"])
            self.assertTrue(by_id["0-50000001"]["is_stale_listing"])
            self.assertTrue(by_id["0-50000001"]["needs_lifecycle_check"])
            self.assertTrue(by_id["0-50000001"]["needs_escalation"])

            self.assertFalse(by_id["0-50000003"]["is_overdue"])
            self.assertFalse(by_id["0-50000003"]["is_stale_listing"])
            self.assertTrue(by_id["0-50000003"]["needs_lifecycle_check"])
            self.assertTrue(by_id["0-50000003"]["needs_escalation"])

            self.assertFalse(by_id["0-50000002"]["is_overdue"])
            self.assertFalse(by_id["0-50000002"]["is_stale_listing"])
            self.assertFalse(by_id["0-50000002"]["needs_lifecycle_check"])
            self.assertFalse(by_id["0-50000002"]["needs_escalation"])

            # M-P0-3: When a subsequent 0-lot MONITOR run advances `state/monitor_runs.json`
            # past 0-50000002's last_seen_at by >1h, 0-50000002 MUST become `is_stale_listing=True`!
            runs_p = td / "state" / "monitor_runs.json"
            runs_p.parent.mkdir(parents=True, exist_ok=True)
            runs_p.write_text(json.dumps({
                "schema_version": 1,
                "updated_at": "2026-12-25T11:30:00Z",
                "runs": {
                    "audi-q3-2021-2024": {
                        "line": "audi-q3-2021-2024",
                        "last_observed_at": "2026-12-25T11:30:00Z",
                        "total_raw": 5,
                        "passed_count": 0,
                        "snapshot_path": "snapshots/audi-q3-2021-2024/2026-12-25T1130Z.csv",
                    }
                },
            }, indent=2) + "\n", encoding="utf-8", newline="\n")
            plan_zero = td / "plan_zero_run.json"
            self.assertEqual(
                history.main(["--repo-root", str(td), "plan", "--now", "2026-12-25T12:00:00Z", "--out", str(plan_zero)]),
                0,
            )
            by_id_z = {x["lot_id"]: x for x in json.loads(plan_zero.read_text(encoding="utf-8"))["selected_lots"]}
            self.assertTrue(by_id_z["0-50000002"]["is_stale_listing"])
            self.assertTrue(by_id_z["0-50000002"]["needs_lifecycle_check"])
            self.assertTrue(by_id_z["0-50000002"]["needs_escalation"])

            # Stale history live_at_gmt (Dec 24) MUST NOT override fresher listing auction_start_gmt (Dec 30):
            # rescheduled lot gets listing date and is_overdue=False
            lots_map2 = reg.load_all_lots(td)
            l_resched = lots_map2["0-41966163"]
            l_resched["last_seen_at"] = "2026-12-25T11:30:00Z"
            l_resched["listing"]["auction_start_gmt"] = "2026-12-30 15:30"
            l_resched["history"] = {
                "iaai_item_id": None, "last_checked_at": "2026-12-24T10:00:00Z", "sold_confirmed": False,
                "latest_status": "Upcoming", "sale_type": None, "seller_reserve_usd": None,
                "current_resolved": {"live_at_gmt": "2026-12-24T14:30:00Z", "current_bid_usd": 100},
                "rounds": [], "unresolved_conflicts": [], "coverage": {},
            }
            reg.save_lot_card(td, l_resched, reg.load_all_vehicles(td)[l_resched["vin"]])
            plan_resched = td / "plan_resched.json"
            self.assertEqual(
                history.main(["--repo-root", str(td), "plan", "--now", "2026-12-25T12:00:00Z", "--out", str(plan_resched)]),
                0,
            )
            by_id_r = {x["lot_id"]: x for x in json.loads(plan_resched.read_text(encoding="utf-8"))["selected_lots"]}
            self.assertEqual(by_id_r["0-41966163"]["snapshot_auction_start_gmt"], "2026-12-30 15:30")
            self.assertFalse(by_id_r["0-41966163"]["is_overdue"])
        finally:
            shutil.rmtree(td, ignore_errors=True)

    def test_confirmed_delisted_transitions_lot_while_no_records_and_unavailable_do_not(self) -> None:
        import registry as reg  # noqa: WPS433

        td = self._init_temp_repo()
        try:
            self.assertEqual(history.normalize_status("Delisted"), "Delisted")
            self.assertEqual(history.normalize_status("Sale Canceled"), "Delisted")
            self.assertEqual(history.normalize_status("Cancelled"), "Delisted")
            self.assertEqual(history.normalize_status("Lot Removed"), "Delisted")
            self.assertEqual(history.normalize_status("Withdrawn"), "Delisted")

            # 0-41966163 gets confirmed "Canceled" from primary IAAI -> transitions to `delisted`
            # 1-75017176 gets only No records + Unavailable (env) -> MUST remain `upcoming` (NEVER delisted / rolled back!)
            raw_del = td / "raw_delisted.json"
            raw_del.write_text(json.dumps({
                "schema_version": 1, "observed_at": "2026-12-25T14:00:00Z", "env": "local_browser",
                "records": [
                    {
                        "vin": "WA1DECF31M1127887", "auction": "IAAI", "lot_id": "0-41966163",
                        "source": "iaai", "coverage": "Data found",
                        "current": {"status": "Canceled"}, "rounds": [],
                    },
                    {
                        "vin": "WA1GAAFY3N2021106", "auction": "Copart", "lot_id": "1-75017176",
                        "source": "finalbid", "coverage": "No records", "rounds": [],
                    },
                    {
                        "vin": "WA1GAAFY3N2021106", "auction": "Copart", "lot_id": "1-75017176",
                        "source": "statvin", "coverage": "Unavailable (env)", "reason": "DNS", "rounds": [],
                    },
                ],
            }), encoding="utf-8", newline="\n")
            rep_del = td / "rep_delisted.json"
            self.assertEqual(history.main(["--repo-root", str(td), "build", "--raw", str(raw_del), "--out", str(rep_del)]), 0)
            rep_data = json.loads(rep_del.read_text(encoding="utf-8"))
            by_lid = {v["lot_id"]: v for v in rep_data["vehicles"]}
            self.assertEqual(by_lid["0-41966163"]["incoming_public_auction_state"], "delisted")
            self.assertIsNone(by_lid["1-75017176"]["incoming_public_auction_state"])

            self.assertEqual(history.main(["--repo-root", str(td), "publish", "--report", str(rep_del)]), 0)
            lots_after = reg.load_all_lots(td)
            self.assertEqual(lots_after["0-41966163"]["auction_state"], "delisted")
            self.assertEqual(lots_after["1-75017176"]["auction_state"], "upcoming")

            # Subsequent plan skips `delisted` lot as FINAL, keeping only `1-75017176`
            plan_after = td / "plan_after_del.json"
            self.assertEqual(history.main(["--repo-root", str(td), "plan", "--out", str(plan_after)]), 0)
            self.assertEqual(
                [x["lot_id"] for x in json.loads(plan_after.read_text(encoding="utf-8"))["selected_lots"]],
                ["1-75017176"],
            )
            self.assertEqual(reg.main(["--repo-root", str(td), "audit"]), 0)
        finally:
            shutil.rmtree(td, ignore_errors=True)

    def test_publish_outputs_modified_files_and_integrates_with_git_sync(self) -> None:
        import git_sync  # noqa: WPS433

        td = self._init_temp_repo()
        origin = Path(tempfile.mkdtemp(prefix="auctioneer_hist_origin_"))
        scratch = Path(tempfile.mkdtemp(prefix="auctioneer_hist_scratch_"))
        try:
            def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
                return subprocess.run(["git", *args], cwd=str(cwd), text=True, capture_output=True, check=True)

            (td / ".github").mkdir(parents=True, exist_ok=True)
            shutil.copy2(REPO_ROOT / ".github" / "ownership.json", td / ".github" / "ownership.json")
            _git(origin, "init", "--bare", "-b", "main")
            _git(td, "init", "-b", "main")
            _git(td, "config", "user.name", "History Bot")
            _git(td, "config", "user.email", "history@example.com")
            _git(td, "remote", "add", "origin", str(origin))
            _git(td, "add", ".")
            _git(td, "commit", "-m", "Initial seed")
            _git(td, "push", "-u", "origin", "main")

            raw = scratch / "raw_sync.json"
            raw.write_text(json.dumps({
                "schema_version": 1, "observed_at": "2026-12-25T15:00:00Z", "env": "local_browser",
                "records": [{
                    "vin": "WA1GAAFY3N2021106", "auction": "Copart", "lot_id": "1-75017176",
                    "source": "copart", "coverage": "Data found",
                    "current": {"status": "Upcoming", "current_bid_usd": 2500, "buy_now_usd": 9899},
                    "rounds": [],
                }],
            }), encoding="utf-8", newline="\n")
            rep_p = scratch / "hist_rep.json"
            pub_p = scratch / "hist_pub.json"
            # build without --write-state -> publish updates registry/ + state/source_metrics.json locally (NO git!)
            self.assertEqual(history.main(["--repo-root", str(td), "build", "--raw", str(raw), "--out", str(rep_p)]), 0)
            self.assertEqual(history.main(["--repo-root", str(td), "publish", "--report", str(rep_p), "--out", str(pub_p)]), 0)

            pub = json.loads(pub_p.read_text(encoding="utf-8"))
            self.assertTrue(pub["published"])
            self.assertNotIn("committed", pub)
            self.assertEqual(pub["commit_subject"], "History check 2026-12-25T15:00:00Z: 1 lots")
            self.assertIn("registry/lots/audi-q5-2021-2024/1-75017176.md", pub["modified_files"])
            self.assertIn("registry/vehicles/audi-q5-2021-2024/WA1GAAFY3N2021106.md", pub["modified_files"])
            self.assertIn("state/source_metrics.json", pub["modified_files"])
            # Confirm history.py did NOT commit on its own
            self.assertEqual(len(_git(td, "log", "--oneline").stdout.splitlines()), 1)

            # Publish cleanly via git_sync --zone core --from-report
            self.assertEqual(git_sync.main(["publish", "--zone", "core", "--repo-root", str(td), "--from-report", str(pub_p)]), 0)
            self.assertEqual(len(_git(td, "log", "--oneline").stdout.splitlines()), 2)
            self.assertEqual(_git(td, "status", "--porcelain").stdout.strip(), "")
            committed = sorted(_git(td, "diff-tree", "--no-commit-id", "--name-only", "-r", "HEAD").stdout.splitlines())
            self.assertEqual(committed, sorted(pub["modified_files"]))
        finally:
            shutil.rmtree(td, ignore_errors=True)
            shutil.rmtree(origin, ignore_errors=True)
            shutil.rmtree(scratch, ignore_errors=True)

    def test_history_sources_only_confirmed_concrete_urls_and_excludes_no_records(self) -> None:
        import registry as reg  # noqa: WPS433

        td = self._init_temp_repo()
        try:
            # Wave 1: 1-75017176 has copart (Data found, no explicit URL -> template),
            # vinscan (Data found), finalbid (No records -> MUST NOT appear!),
            # statvin (Unavailable (env) -> MUST NOT appear!).
            # 0-41966163 has finalbid (Data found with concrete URL + iaai_item_id),
            # iaai (Data found -> item URL from iaai_item_id), bid_rider (Data found).
            raw1 = td / "raw_src1.json"
            raw1.write_text(json.dumps({
                "schema_version": 1,
                "observed_at": "2026-12-25T10:00:00Z",
                "env": "local_browser",
                "records": [
                    {"vin": "WA1GAAFY3N2021106", "auction": "Copart", "lot_id": "1-75017176", "source": "copart", "coverage": "Data found", "current": {"status": "Upcoming", "current_bid_usd": 100}, "rounds": []},
                    {"vin": "WA1GAAFY3N2021106", "auction": "Copart", "lot_id": "1-75017176", "source": "vinscan", "source_url": "https://vinscan.ge/", "coverage": "Data found", "current": {"status": "Upcoming", "current_bid_usd": 100}, "rounds": []},
                    {"vin": "WA1GAAFY3N2021106", "auction": "Copart", "lot_id": "1-75017176", "source": "finalbid", "source_url": "https://finalbid.vin/en/audi/q5/2022/75017176-WA1GAAFY3N2021106", "coverage": "No records", "rounds": []},
                    {"vin": "WA1GAAFY3N2021106", "auction": "Copart", "lot_id": "1-75017176", "source": "statvin", "coverage": "Unavailable (env)", "reason": "DNS", "rounds": []},
                    {"vin": "WA1DECF31M1127887", "auction": "IAAI", "lot_id": "0-41966163", "source": "finalbid", "coverage": "Data found", "iaai_item_id": "42457596", "current": {"status": "Upcoming", "current_bid_usd": 25}, "rounds": []},
                    {"vin": "WA1DECF31M1127887", "auction": "IAAI", "lot_id": "0-41966163", "source": "iaai", "coverage": "Data found", "current": {"status": "Upcoming", "buy_now_usd": 10275}, "rounds": []},
                    {"vin": "WA1DECF31M1127887", "auction": "IAAI", "lot_id": "0-41966163", "source": "bid_rider", "source_url": "https://bid-rider.com/vin/WA1DECF31M1127887", "coverage": "Data found", "current": {"status": "Upcoming"}, "rounds": []},
                ],
            }), encoding="utf-8", newline="\n")
            rep1 = td / "rep_src1.json"
            self.assertEqual(history.main(["--repo-root", str(td), "build", "--raw", str(raw1), "--out", str(rep1)]), 0)
            self.assertEqual(history.main(["--repo-root", str(td), "publish", "--report", str(rep1)]), 0)

            lots1 = reg.load_all_lots(td)
            q5_srcs = lots1["1-75017176"]["history"]["sources"]
            self.assertEqual([s["id"] for s in q5_srcs], ["copart", "vinscan"])
            self.assertEqual(q5_srcs[0]["url"], "https://www.copart.com/lot/75017176")
            # Bare base_url from raw was ignored in favor of concrete template URL
            self.assertEqual(q5_srcs[1]["url"], "https://vinscan.ge/vin/WA1GAAFY3N2021106")
            q5_md = (td / "registry" / "lots" / "audi-q5-2021-2024" / "1-75017176.md").read_text(encoding="utf-8")
            self.assertIn("**Источники истории:** [Copart](https://www.copart.com/lot/75017176) · [VinScan.ge](https://vinscan.ge/vin/WA1GAAFY3N2021106)", q5_md)
            self.assertNotIn("FinalBid", q5_md)
            self.assertNotIn("Stat.vin", q5_md)

            q3_srcs = lots1["0-41966163"]["history"]["sources"]
            self.assertEqual([s["id"] for s in q3_srcs], ["iaai", "finalbid", "bid_rider"])
            self.assertEqual(q3_srcs[0]["url"], "https://www.iaai.com/vehicledetail/42457596~US")
            self.assertEqual(q3_srcs[1]["url"], "https://finalbid.vin/en/audi/q3/2021/41966163-WA1DECF31M1127887")
            self.assertEqual(q3_srcs[2]["url"], "https://bid-rider.com/en/vin/WA1DECF31M1127887")

            # Wave 2: Partial recheck on Q3 checks only iaai (Data found) and finalbid (No records):
            # -> bid_rider preserved from Wave 1, finalbid removed because No records!
            raw2 = td / "raw_src2.json"
            raw2.write_text(json.dumps({
                "schema_version": 1,
                "observed_at": "2026-12-25T11:00:00Z",
                "env": "local_browser",
                "records": [
                    {"vin": "WA1DECF31M1127887", "auction": "IAAI", "lot_id": "0-41966163", "source": "iaai", "coverage": "Data found", "current": {"status": "Upcoming", "buy_now_usd": 10275}, "rounds": []},
                    {"vin": "WA1DECF31M1127887", "auction": "IAAI", "lot_id": "0-41966163", "source": "finalbid", "coverage": "No records", "rounds": []},
                ],
            }), encoding="utf-8", newline="\n")
            rep2 = td / "rep_src2.json"
            self.assertEqual(history.main(["--repo-root", str(td), "build", "--raw", str(raw2), "--out", str(rep2)]), 0)
            self.assertEqual(history.main(["--repo-root", str(td), "publish", "--report", str(rep2)]), 0)

            lots2 = reg.load_all_lots(td)
            self.assertEqual([s["id"] for s in lots2["0-41966163"]["history"]["sources"]], ["iaai", "bid_rider"])
            self.assertEqual(reg.main(["--repo-root", str(td), "audit"]), 0)
        finally:
            shutil.rmtree(td, ignore_errors=True)

    def test_t2_counteroffer_hhmm_comparison_and_reset_via_history_publish(self) -> None:
        import registry as reg  # noqa: WPS433

        td = self._init_temp_repo()
        try:
            # Put 1-75017176 (listing.auction_start_gmt="2026-12-29 18:00") into bidding + counteroffer ($15,500)
            self.assertEqual(
                reg.main([
                    "--repo-root", str(td), "decide",
                    "--lot", "1-75017176",
                    "--decision", "bidding",
                    "--auction-state", "counteroffer",
                    "--counteroffer", "15500",
                ]),
                0,
            )

            # Case A: Same timestamp formatted with 'T' ("2026-12-29T18:00:00Z" == "2026-12-29 18:00") ->
            # MUST NOT falsely trigger new future round (old string comparison 'T' > ' ' bug!)
            raw_same = td / "raw_co_same.json"
            raw_same.write_text(json.dumps({
                "schema_version": 1, "observed_at": "2026-12-29T16:00:00Z", "env": "local_browser",
                "records": [{
                    "vin": "WA1GAAFY3N2021106", "auction": "Copart", "lot_id": "1-75017176",
                    "source": "copart", "coverage": "Data found",
                    "current": {"status": "Upcoming", "current_bid_usd": 14000, "live_at_raw": "Tue. Dec 29, 2026 10:00 PM GMT+4"},
                    "rounds": [],
                }],
            }), encoding="utf-8")
            rep_same = td / "rep_co_same.json"
            self.assertEqual(history.main(["--repo-root", str(td), "build", "--raw", str(raw_same), "--out", str(rep_same)]), 0)
            self.assertEqual(history.main(["--repo-root", str(td), "publish", "--report", str(rep_same)]), 0)
            lot_same = reg.load_all_lots(td)["1-75017176"]
            self.assertEqual(lot_same["auction_state"], "counteroffer")
            self.assertEqual(lot_same["counteroffer_usd"], 15500)
            self.assertEqual(reg.main(["--repo-root", str(td), "audit"]), 0)

            # Case B: Same day, strictly later future HH:MM (20:00 GMT vs 18:00 GMT, observed at 17:00 GMT) ->
            # MUST transition to `upcoming` AND clear `counteroffer_usd = None` so audit stays 0!
            raw_later = td / "raw_co_later.json"
            raw_later.write_text(json.dumps({
                "schema_version": 1, "observed_at": "2026-12-29T17:00:00Z", "env": "local_browser",
                "records": [{
                    "vin": "WA1GAAFY3N2021106", "auction": "Copart", "lot_id": "1-75017176",
                    "source": "copart", "coverage": "Data found",
                    "current": {"status": "Upcoming", "current_bid_usd": 500, "live_at_raw": "Wed. Dec 30, 2026 12:00 AM GMT+4"},
                    "rounds": [],
                }],
            }), encoding="utf-8")
            rep_later = td / "rep_co_later.json"
            self.assertEqual(history.main(["--repo-root", str(td), "build", "--raw", str(raw_later), "--out", str(rep_later)]), 0)
            self.assertEqual(history.main(["--repo-root", str(td), "publish", "--report", str(rep_later)]), 0)
            lot_later = reg.load_all_lots(td)["1-75017176"]
            self.assertEqual(lot_later["decision"], "bidding")
            self.assertEqual(lot_later["auction_state"], "upcoming")
            self.assertIsNone(lot_later["counteroffer_usd"])
            self.assertEqual(reg.main(["--repo-root", str(td), "audit"]), 0)
        finally:
            shutil.rmtree(td, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
