import json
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
        (td / "rules").mkdir()
        (td / "state").mkdir()
        (td / "snapshots" / "audi-q5-2021-2024").mkdir(parents=True)
        shutil.copy2(REPO_ROOT / "rules" / "history_sources.yaml", td / "rules" / "history_sources.yaml")

        # Create a MERGED card in main/registry/
        merged_dir = td / "registry" / "audi-q5-2021-2024"
        merged_dir.mkdir(parents=True)
        (merged_dir / "1-75017176.md").write_text(
            "---\nlot_id: 1-75017176\nsearch: audi-q5-2021-2024\nauction: Copart\n"
            "vin: WA1GAAFY3N2021106\nyear: 2022\ntrim: Premium 45 TFSI\nstatus: active\n"
            "url: https://bid.cars/en/lot/1-75017176\n---\n\n# 2022 Audi Q5 — 1-75017176\n\n"
            "## Резюме\n\n## Аукцион\n\nДанные снапшота.\n\n## Смежные источники\n\n## Открытые вопросы\n",
            encoding="utf-8",
            newline="\n",
        )
        # Snapshot
        (td / "snapshots" / "audi-q5-2021-2024" / "2026-12-23T0646Z.csv").write_text(
            "lot_id,auction,year,trim,vin,mileage_k,mileage_conf,seller,seller_status,sale_doc,export_ok,location,damage,status,est_min_usd,est_max_usd,auction_start_gmt,current_bid_usd,buy_now_usd,url,secondary_damage,sale_status\n"
            "1-75017176,Copart,2022,Premium 45 TFSI,WA1GAAFY3N2021106,72,2,Bristol West,insurer,SC (MO),yes,St. Louis,Front end,Run and Drive,8540,12560,2026-12-29 18:00,0,9899,https://bid.cars/en/lot/1-75017176,,upcoming\n"
            "0-41966163,IAAI,2021,Premium 45 TFSI,WA1DECF31M1127887,52,100,Progressive,insurer,Rebuildable (FL),yes,Tampa North,Left front,Run and Drive,6910,11820,2026-12-24 14:30,25,10275,https://bid.cars/en/lot/0-41966163,,upcoming\n",
            encoding="utf-8",
            newline="\n",
        )

        subprocess.run(["git", "init", "-b", "main"], cwd=str(td), check=True, capture_output=True)
        subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(td), check=True, capture_output=True)
        subprocess.run(["git", "config", "user.name", "Test"], cwd=str(td), check=True, capture_output=True)
        subprocess.run(["git", "add", "."], cwd=str(td), check=True, capture_output=True)
        subprocess.run(["git", "commit", "-m", "init"], cwd=str(td), check=True, capture_output=True)

        # Create an OPEN lot branch lot/0-41966163 with strictly 1 card file
        subprocess.run(["git", "checkout", "-b", "lot/0-41966163"], cwd=str(td), check=True, capture_output=True)
        q3_dir = td / "registry" / "audi-q3-2021-2024"
        q3_dir.mkdir(parents=True)
        (q3_dir / "0-41966163.md").write_text(
            "---\nlot_id: 0-41966163\nsearch: audi-q3-2021-2024\nauction: IAAI\n"
            "vin: WA1DECF31M1127887\nyear: 2021\ntrim: Premium 45 TFSI\nstatus: active\n"
            "url: https://bid.cars/en/lot/0-41966163\n---\n\n# 2021 Audi Q3 — 0-41966163\n\n"
            "## Резюме\n\n## Аукцион\n\nДанные снапшота.\n\n## Смежные источники\n\n## Открытые вопросы\n",
            encoding="utf-8",
            newline="\n",
        )
        subprocess.run(["git", "add", "registry/audi-q3-2021-2024/0-41966163.md"], cwd=str(td), check=True, capture_output=True)
        subprocess.run(["git", "commit", "-m", "Add lot 0-41966163"], cwd=str(td), check=True, capture_output=True)
        subprocess.run(["git", "checkout", "main"], cwd=str(td), check=True, capture_output=True)
        return td

    def test_plan_build_diff_and_publish_both_open_and_merged_including_sold_flip(self) -> None:
        td = self._init_temp_repo()
        try:
            # 1) Plan discovers MERGED (priority 0) + OPEN (priority 1)
            plan_path = td / "plan.json"
            rc = history.main(["--repo-root", str(td), "plan", "--offline", "--env", "local_browser", "--out", str(plan_path)])
            self.assertEqual(rc, 0)
            plan = json.loads(plan_path.read_text(encoding="utf-8"))
            self.assertEqual(plan["selected_count"], 2)
            self.assertEqual(plan["selected_lots"][0]["lot_id"], "1-75017176")
            self.assertEqual(plan["selected_lots"][0]["pr_state"], "MERGED")
            self.assertEqual(plan["selected_lots"][1]["lot_id"], "0-41966163")
            self.assertEqual(plan["selected_lots"][1]["pr_state"], "OPEN")

            # 2) First build (baseline) using compact TSV input!
            tsv1 = td / "raw1.tsv"
            tsv1.write_text(
                "# observed_at=2026-12-23T09:00:00Z env=local_browser\n"
                "record_type\tvin\tauction\tlot_id\tsource\tsource_url\tcoverage\tevent_type\tevent_at_raw\tsource_timezone\tsale_type\tstatus_or_result\tcurrent_bid_usd\tbuy_now_usd\tseller_reserve_usd\tbid_amount_usd\tbid_type\tiaai_item_id\tevidence\treason\n"
                "current\tWA1GAAFY3N2021106\tCopart\t1-75017176\tcopart\thttps://www.copart.com/lot/75017176\tData found\tLive\tTue. Dec 29, 2026 10:00 PM GMT+4\t\tMinimum bid\tUpcoming\t$0\t$9,899\t\t\t\t\tCopart live\t\n"
                "current\tWA1DECF31M1127887\tIAAI\t0-41966163\tfinalbid\thttps://finalbid.vin/en/audi/q3/2021/41966163-WA1DECF31M1127887\tData found\tLive\tDec 24, 2026\t\tOn approval\tUpcoming\t$25\t$10,275\t$10,275\t\t\t42457596\tFinalBid live\t\n"
                "round\tWA1DECF31M1127887\tIAAI\t0-41966163\tbidcars\thttps://bid.cars/en/lot/0-41966163\tData found\tAuction\t2026-12-17\t\t\tNot Sold\t\t\t\t$8,425\tFinal Bid\t\tBidCars history\t\n"
                "round\tWA1DECF31M1127887\tIAAI\t0-41966163\tlesniewski\thttps://lesniewskiauction.com/en/vin/WA1DECF31M1127887\tData found\tAuction\t2026-12-17\t\t\tNot Sold\t\t\t\t$8,425\tLast Pre-bid\t\tLesniewski\t\n"
                "round\tWA1DECF31M1127887\tIAAI\t0-41966163\tlesniewski\thttps://lesniewskiauction.com/en/vin/WA1DECF31M1127887\tData found\tAuction\t2026-12-17\t\t\tNot Sold\t\t\t\t$8,425\tLast Pre-bid\t\tLesniewski dup\t\n",
                encoding="utf-8",
                newline="\n",
            )
            rep1_path = td / "rep1.json"
            rc = history.main(["--repo-root", str(td), "build", "--offline", "--raw", str(tsv1), "--write-state", "--out", str(rep1_path)])
            self.assertEqual(rc, 0)
            rep1 = json.loads(rep1_path.read_text(encoding="utf-8"))
            self.assertEqual(rep1["vehicles_count"], 2)
            v_q3 = next(v for v in rep1["vehicles"] if v["lot_id"] == "0-41966163")
            self.assertTrue(v_q3["is_baseline"])
            self.assertEqual(v_q3["changes"], [])
            self.assertEqual(v_q3["iaai_item_id"], "42457596")
            self.assertEqual(len(v_q3["rounds"]), 1)
            self.assertEqual(v_q3["rounds"][0]["final_bid_usd"], 8425)
            self.assertEqual(v_q3["rounds"][0]["last_prebid_usd"], 8425)

            # 3) Publish (no-push) updates MERGED card in main AND OPEN card in lot/0-41966163
            rc = history.main(["--repo-root", str(td), "publish", "--report", str(rep1_path), "--no-push"])
            self.assertEqual(rc, 0)
            merged_card_text = (td / "registry" / "audi-q5-2021-2024" / "1-75017176.md").read_text(encoding="utf-8")
            self.assertIn("### Актуальное состояние и история", merged_card_text)
            self.assertIn("status: active", merged_card_text)
            open_card_text = subprocess.run(
                ["git", "show", "lot/0-41966163:registry/audi-q3-2021-2024/0-41966163.md"],
                cwd=str(td), text=True, encoding="utf-8", capture_output=True, check=True,
            ).stdout
            self.assertIn("### Актуальное состояние и история", open_card_text)
            self.assertIn("$10,275", open_card_text)

            # 4) Second build (recheck): Q5 bid jumps $0 -> $4,500; Q3 is confirmed SOLD!
            raw2 = td / "raw2.json"
            raw2.write_text(json.dumps({
                "schema_version": 1,
                "observed_at": "2026-12-24T18:00:00Z",
                "env": "local_browser",
                "records": [
                    {
                        "vin": "WA1GAAFY3N2021106",
                        "auction": "Copart",
                        "lot_id": "1-75017176",
                        "source": "copart",
                        "coverage": "Data found",
                        "current": {
                            "status": "Upcoming",
                            "sale_type": "Minimum bid",
                            "current_bid_usd": 4500,
                            "buy_now_usd": 9899,
                            "live_at_raw": "2026-12-29T18:00:00Z",
                        },
                        "rounds": [],
                    },
                    {
                        "vin": "WA1DECF31M1127887",
                        "auction": "IAAI",
                        "lot_id": "0-41966163",
                        "source": "finalbid",
                        "coverage": "Data found",
                        "current": {"status": "Sold", "current_bid_usd": 9600},
                        "rounds": [
                            {"event_at_raw": "2026-12-24", "lot_id": "0-41966163", "bid_amount_usd": 9600, "bid_type": "Sold Price", "result": "Sold"},
                        ],
                    },
                    {
                        "vin": "WA1DECF31M1127887",
                        "auction": "IAAI",
                        "lot_id": "0-41966163",
                        "source": "bidcars",
                        "coverage": "Data found",
                        "current": {"status": "Sold", "current_bid_usd": 9600},
                        "rounds": [
                            {"event_at_raw": "2026-12-24", "lot_id": "0-41966163", "bid_amount_usd": 9600, "bid_type": "Final Bid", "result": "Sold"},
                        ],
                    },
                ],
            }), encoding="utf-8", newline="\n")

            rep2_path = td / "rep2.json"
            rc = history.main(["--repo-root", str(td), "build", "--offline", "--raw", str(raw2), "--write-state", "--out", str(rep2_path)])
            self.assertEqual(rc, 0)
            rep2 = json.loads(rep2_path.read_text(encoding="utf-8"))
            v_q5_2 = next(v for v in rep2["vehicles"] if v["lot_id"] == "1-75017176")
            v_q3_2 = next(v for v in rep2["vehicles"] if v["lot_id"] == "0-41966163")

            self.assertFalse(v_q5_2["is_baseline"])
            self.assertTrue(any(c["field"] == "current_bid_usd" and c["from"] == 0 and c["to"] == 4500 for c in v_q5_2["changes"]))
            self.assertTrue(v_q3_2["sold_confirmed"])
            self.assertEqual(len(v_q3_2["rounds"]), 2)

            # 5) Publish flips frontmatter `status: active` -> `status: sold` on OPEN lot/0-41966163
            rc = history.main(["--repo-root", str(td), "publish", "--report", str(rep2_path), "--no-push"])
            self.assertEqual(rc, 0)
            open_card_sold = subprocess.run(
                ["git", "show", "lot/0-41966163:registry/audi-q3-2021-2024/0-41966163.md"],
                cwd=str(td), text=True, encoding="utf-8", capture_output=True, check=True,
            ).stdout
            self.assertIn("status: sold", open_card_sold)
            self.assertNotIn("status: active", open_card_sold)

            # 6) Next plan automatically excludes sold lot 0-41966163, unless passed via --lots!
            plan2_path = td / "plan2.json"
            rc = history.main(["--repo-root", str(td), "plan", "--offline", "--out", str(plan2_path)])
            self.assertEqual(rc, 0)
            plan2 = json.loads(plan2_path.read_text(encoding="utf-8"))
            self.assertEqual(plan2["selected_count"], 1)
            self.assertEqual(plan2["skipped_sold"], 1)
            self.assertEqual(plan2["selected_lots"][0]["lot_id"], "1-75017176")

            # Explicit --lots overrides sold exclusion
            plan3_path = td / "plan3.json"
            rc = history.main(["--repo-root", str(td), "plan", "--offline", "--lots", "0-41966163", "--out", str(plan3_path)])
            self.assertEqual(rc, 0)
            plan3 = json.loads(plan3_path.read_text(encoding="utf-8"))
            self.assertEqual(plan3["selected_count"], 1)
            self.assertEqual(plan3["selected_lots"][0]["lot_id"], "0-41966163")
        finally:
            shutil.rmtree(td, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
