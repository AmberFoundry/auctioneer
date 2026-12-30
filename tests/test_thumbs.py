"""Unit and integration tests for tools/thumbs.py (VinScan.ge SSR + local WebP fallback)."""

from __future__ import annotations

import base64
import json
import re
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "tools"))

import registry as reg  # noqa: E402
import thumbs  # noqa: E402


# Minimal valid 1x1 lossless WebP image (VP8L)
TINY_WEBP_BYTES = base64.b64decode(
    "UklGRh4AAABXRUJQVlA4TBEAAAAvAAAAAAfQ//73v/+BiOh/AAA="
)

SAMPLE_IAAI_HTML = """<!doctype html>
<html><head>
<meta name="description" content="2022 Audi Q5, VIN WA1EAAFY8N2064749: IAAI ლოტი 46506882, აუქციონი 2026-12-28">
<meta property="og:image" content="https://vinscan.ge/api/img/2022-audi-q5-wa1eaafy8n2064749-1.webp?src=https%3A%2F%2Fvis.iaai.com%2Fdeepzoom%3FimageKey%3D47007303~SID~B669~S0~I1~RW2576~H1932~TH0%26level%3D12&amp;w=1200">
</head><body>ok</body></html>"""

SAMPLE_COPART_HTML = """<!doctype html>
<html><head>
<meta name="description" content="2021 Audi Q5 e, VIN WA1E2AFY3M2125209: Copart ლოტი 78157156, აუქციონი 2026-12-28">
<meta property="og:image" content="https://vinscan.ge/api/img/2021-audi-q5-e-wa1e2afy3m2125209-1.webp?src=https%3A%2F%2Fcs.copart.com%2Fv1%2FAUTH_svc.pdoc00001%2Fids-c-prod-lpp%2F1126%2F183c39e7b9f04ee98c028c6f50265e45_hrs.jpg&amp;w=1200">
</head><body>ok</body></html>"""

SAMPLE_EMPTY_HTML = """<!doctype html>
<html><head><title>VinScan.ge</title><meta property="og:image" content="https://vinscan.ge/og-default.png"></head><body>Not found</body></html>"""

SAMPLE_SKELETON_HTML = """<!doctype html>
<html><head>
<meta name="description" content="2023 Audi Q5 - უფასო VIN შემოწმება: Copart და IAAI აუქციონების ისტორია">
</head><body></body></html>"""

SAMPLE_BID_RIDER_HTML = """<!doctype html>
<html><head>
<meta property="og:image" content="https://i1.carstat.dev/copart/volkswagen/tiguan/2021/75455756/3VV4B7AX2MM155900-1-b2fc8d9612cb-e27a38260121.webp">
</head><body>
<img src="https://cs.copart.com/v1/AUTH_svc.pdoc00001/ids-c-prod-lpp/1126/e8c4508cfe274afba0abd4ed6b2ccd6c_hrs.jpg">
</body></html>"""

SAMPLE_BID_RIDER_ARCHIVE_ONLY_HTML = """<!doctype html>
<html><head>
<meta property="og:image" content="https://i1.carstat.dev/copart/volkswagen/tiguan/2021/99999999/WA1GAAFY1R2000111-1-abcdef123456-111122223333.webp">
</head><body></body></html>"""


class TestVinscanParsingAndValidation(unittest.TestCase):
    def test_parse_iaai_derives_resizer_and_vinscan_fallback(self) -> None:
        res = thumbs.parse_vinscan_html(
            SAMPLE_IAAI_HTML,
            expected_vin="WA1EAAFY8N2064749",
            expected_lot_id="0-46506882",
        )
        self.assertEqual(res["status"], "ok")
        self.assertTrue(res["thumb_url"].startswith("https://vis.iaai.com/resizer?"))
        self.assertIn("47007303", res["thumb_url"])
        self.assertIn("width=400", res["thumb_url"])
        self.assertTrue(res["thumb_fallback_url"].startswith("https://vinscan.ge/api/img/"))
        self.assertIn("w=400", res["thumb_fallback_url"])

    def test_parse_copart_derives_ful_jpg_and_vinscan_fallback(self) -> None:
        res = thumbs.parse_vinscan_html(
            SAMPLE_COPART_HTML,
            expected_vin="WA1E2AFY3M2125209",
            expected_lot_id="1-78157156",
        )
        self.assertEqual(res["status"], "ok")
        self.assertEqual(
            res["thumb_url"],
            "https://cs.copart.com/v1/AUTH_svc.pdoc00001/ids-c-prod-lpp/1126/183c39e7b9f04ee98c028c6f50265e45_ful.jpg",
        )
        self.assertTrue(res["thumb_fallback_url"].startswith("https://vinscan.ge/api/img/"))
        self.assertIn("w=400", res["thumb_fallback_url"])

    def test_parse_rejects_relist_lot_mismatch(self) -> None:
        res = thumbs.parse_vinscan_html(
            SAMPLE_IAAI_HTML,
            expected_vin="WA1EAAFY8N2064749",
            expected_lot_id="0-99999999",
        )
        self.assertEqual(res["status"], "lot_mismatch")
        self.assertEqual(res["found_lot_id"], "0-46506882")
        self.assertIsNone(res["thumb_url"])

    def test_parse_rejects_vin_mismatch_and_missing_photo(self) -> None:
        res = thumbs.parse_vinscan_html(
            SAMPLE_IAAI_HTML,
            expected_vin="WA1GAAFY0R2000001",
            expected_lot_id="0-46506882",
        )
        self.assertEqual(res["status"], "vin_mismatch")

        res2 = thumbs.parse_vinscan_html(
            SAMPLE_EMPTY_HTML,
            expected_vin="WA1GAAFY0R2000001",
            expected_lot_id="0-46506882",
        )
        self.assertEqual(res2["status"], "not_found")

        res3 = thumbs.parse_vinscan_html(
            SAMPLE_SKELETON_HTML,
            expected_vin="WA1GAAFY0R2000001",
            expected_lot_id="0-46506882",
        )
        self.assertEqual(res3["status"], "skeleton_or_rate_limited")

    def test_bid_rider_secondary_source_and_lot_mismatch(self) -> None:
        ok = thumbs.parse_bid_rider_html(
            SAMPLE_BID_RIDER_HTML,
            expected_vin="3VV4B7AX2MM155900",
            expected_lot_id="1-75455756",
        )
        self.assertEqual(ok["status"], "ok")
        self.assertEqual(
            ok["thumb_url"],
            "https://cs.copart.com/v1/AUTH_svc.pdoc00001/ids-c-prod-lpp/1126/e8c4508cfe274afba0abd4ed6b2ccd6c_ful.jpg",
        )

        mis = thumbs.parse_bid_rider_html(
            SAMPLE_BID_RIDER_HTML,
            expected_vin="3VV4B7AX2MM155900",
            expected_lot_id="1-88888888",
        )
        self.assertEqual(mis["status"], "lot_mismatch")

        # Full cascade: VinScan skeleton -> falls back to Bid Rider upstream URL
        res = thumbs.resolve_lot_thumb(
            "1-75455756",
            "3VV4B7AX2MM155900",
            verify=True,
            fetcher=lambda _v: (200, SAMPLE_SKELETON_HTML),
            bid_rider_fetcher=lambda _v: (200, SAMPLE_BID_RIDER_HTML),
            verifier=lambda _u: True,
        )
        self.assertEqual(res["status"], "ok")
        self.assertEqual(res["source"], "bid_rider")
        self.assertTrue(res["thumb_url"].endswith("_ful.jpg"))

    def test_resolve_promotes_vinscan_fallback_when_upstream_expired(self) -> None:
        def fake_fetch(_vin: str) -> tuple[int, str]:
            return 200, SAMPLE_IAAI_HTML

        def fake_verify(url: str) -> bool:
            return url.startswith("https://vinscan.ge/")

        res = thumbs.resolve_lot_thumb(
            "0-46506882",
            "WA1EAAFY8N2064749",
            verify=True,
            fetcher=fake_fetch,
            verifier=fake_verify,
        )
        self.assertEqual(res["status"], "ok")
        self.assertTrue(res["thumb_url"].startswith("https://vinscan.ge/api/img/"))
        self.assertIsNone(res["thumb_fallback_url"])
        self.assertTrue(res.get("promoted_fallback"))

    def test_validate_thumb_ref_enforces_allowlist_and_local_pattern(self) -> None:
        self.assertIsNone(thumbs.validate_thumb_ref(None))
        self.assertIsNone(thumbs.validate_thumb_ref("https://vis.iaai.com/resizer?imageKeys=abc&width=400&height=300"))
        self.assertIsNone(thumbs.validate_thumb_ref("https://cs.copart.com/v1/abc_ful.jpg"))
        self.assertIsNone(thumbs.validate_thumb_ref("https://vinscan.ge/api/img/test.webp?src=x&w=400"))
        self.assertIsNone(thumbs.validate_thumb_ref("thumbs/0-46506882.webp"))

        self.assertIsNotNone(thumbs.validate_thumb_ref("https://evil.example.com/x.jpg"))
        self.assertIsNotNone(thumbs.validate_thumb_ref("http://vis.iaai.com/x.jpg"))
        self.assertIsNotNone(thumbs.validate_thumb_ref("../secret.webp"))
        self.assertIsNotNone(thumbs.validate_thumb_ref("thumbs/not-a-lot.jpg"))


class TestRegistryBackfillAndLocalWebpFallback(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="auctioneer-thumbs-test-"))
        for sub in ("rules", "searches"):
            shutil.copytree(REPO_ROOT / sub, self.tmp / sub)
        for sf in (self.tmp / "searches").glob("*.yaml"):
            sf.write_text(
                re.sub(r"(?m)^status:\s+\S+", "status: active", sf.read_text(encoding="utf-8")),
                encoding="utf-8",
                newline="\n",
            )
        # Seed 2 lots: one resolvable via VinScan, one missing (triggers local WebP fallback)
        for vin, lid in [
            ("WA1EAAFY8N2064749", "0-46506882"),
            ("WA1GAAFY1R2000111", "1-99999999"),
        ]:
            v = {
                "schema_version": 3, "entity": "vehicle", "vin": vin, "line": "audi-q5-2021-2024",
                "vehicle": {"make": "Audi", "model": "Q5", "year": 2022, "manufacture_year": None, "manufacture_date_raw": None, "trim": "Premium Plus", "engine": "45 TFSI", "body": "SUV", "drive": "AWD", "confirmed_packages": [], "window_sticker_source": None, "first_seen_at": "2026-12-26T00:00:00Z"},
                "provenance": {},
                "external_history_rounds": [],
            }
            l = {
                "schema_version": 3, "entity": "lot", "lot_id": lid, "vin": vin, "line": "audi-q5-2021-2024",
                "platform": "IAAI" if lid.startswith("0-") else "Copart",
                "url": f"https://bid.cars/en/lot/{lid}",
                "first_seen_at": "2026-12-26T00:00:00Z", "last_seen_at": "2026-12-26T00:00:00Z",
                "first_snapshot": "snapshots/audi-q5-2021-2024/2026-12-26T0000Z.csv",
                "auction_state": "upcoming", "decision": "new", "decision_reason": None, "decision_at": None,
                "v_limit_usd": None, "counteroffer_usd": None,
                "listing": {"mileage_k": 20, "mileage_conf": 100, "odometer_status": "Actual", "seller": "Geico", "seller_approved": True, "seller_status": "insurer", "sale_doc": "Salvage (OH)", "export_ok": True, "location": "Columbus (OH)", "damage": "Front end", "secondary_damage": None, "secondary_checked": True, "vehicle_status": "Run and Drive", "airbags": "Intact", "keys": "Present", "est_min_usd": 12000, "est_max_usd": 17000, "auction_start_gmt": "2026-12-29 15:00", "current_bid_usd": 0, "buy_now_usd": None, "open_questions": []},
                "media": None, "history": None, "repair": None, "value": None,
            }
            reg.save_vehicle_card(self.tmp, v, [l])
            reg.save_lot_card(self.tmp, l, v, sibling_lots=[l])

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_resolve_with_local_webp_fallback_and_audit(self) -> None:
        fb_dir = self.tmp / "raw_thumbs"
        fb_dir.mkdir()
        (fb_dir / "1-99999999.webp").write_bytes(TINY_WEBP_BYTES)

        def fake_fetch(vin: str) -> tuple[int, str]:
            if vin == "WA1EAAFY8N2064749":
                return 200, SAMPLE_IAAI_HTML
            return 404, SAMPLE_EMPTY_HTML

        rep = thumbs.resolve_registry_thumbs(
            self.tmp,
            verify=True,
            workers=1,
            delay=0.0,
            fallback_dir=fb_dir,
            write=True,
            fetcher=fake_fetch,
            bid_rider_fetcher=lambda _v: (404, ""),
            verifier=lambda _u: True,
        )
        self.assertEqual(rep["resolved_count"], 1)
        self.assertEqual(rep["fallback_local_count"], 1)
        self.assertEqual(rep["missing_count"], 0)
        self.assertEqual(
            rep["modified_files"],
            sorted([
                "docs/thumbs/1-99999999.webp",
                "registry/lots/audi-q5-2021-2024/0-46506882.md",
                "registry/lots/audi-q5-2021-2024/1-99999999.md",
            ]),
        )
        self.assertEqual(rep["commit_subject"], "Thumbs resolve: 1 external, 1 local")
        self.assertIn("resolved: 1", rep["commit_body"])
        self.assertIn("fallback_local: 1", rep["commit_body"])

        lots = reg.load_all_lots(self.tmp)
        self.assertTrue(lots["0-46506882"]["media"]["thumb_url"].startswith("https://vis.iaai.com/resizer?"))
        self.assertTrue(lots["0-46506882"]["media"]["thumb_fallback_url"].startswith("https://vinscan.ge/api/img/"))
        self.assertEqual(lots["0-46506882"]["media"]["source"], "vinscan")
        self.assertNotIn("thumb_url", lots["0-46506882"]["listing"])
        self.assertEqual(lots["1-99999999"]["media"]["thumb_url"], "thumbs/1-99999999.webp")
        self.assertEqual(lots["1-99999999"]["media"]["source"], "local_webp")
        self.assertTrue((self.tmp / "docs" / "thumbs" / "1-99999999.webp").is_file())

        # Both registry audit and thumbs audit pass
        self.assertEqual(reg.main(["--repo-root", str(self.tmp), "audit"]), 0)
        self.assertEqual(thumbs.main(["--repo-root", str(self.tmp), "audit"]), 0)

        # Exported JSON carries media.thumb_url + media.thumb_fallback_url
        bundle = reg.build_board_json(self.tmp, commit_sha="deadbeef")
        by_id = {x["lot_id"]: x for x in bundle["lots"]}
        self.assertEqual(by_id["1-99999999"]["media"]["thumb_url"], "thumbs/1-99999999.webp")
        self.assertTrue(by_id["0-46506882"]["media"]["thumb_url"].startswith("https://vis.iaai.com/"))

        # Deleting the local WebP file causes registry audit to fail!
        (self.tmp / "docs" / "thumbs" / "1-99999999.webp").unlink()
        self.assertEqual(reg.main(["--repo-root", str(self.tmp), "audit"]), reg.EXIT_AUDIT_FAIL)

    def test_auto_download_archive_image_to_local_webp_fallback(self) -> None:
        rep = thumbs.resolve_registry_thumbs(
            self.tmp,
            lot_ids=["1-99999999"],
            verify=True,
            workers=1,
            delay=0.0,
            write=True,
            fetcher=lambda _v: (404, SAMPLE_EMPTY_HTML),
            bid_rider_fetcher=lambda _v: (200, SAMPLE_BID_RIDER_ARCHIVE_ONLY_HTML),
            verifier=lambda _u: False,
            bytes_fetcher=lambda _u: TINY_WEBP_BYTES,
        )
        self.assertEqual(rep["fallback_local_count"], 1)
        self.assertEqual(rep["missing_count"], 0)
        lots = reg.load_all_lots(self.tmp)
        self.assertEqual(lots["1-99999999"]["media"]["thumb_url"], "thumbs/1-99999999.webp")
        self.assertTrue((self.tmp / "docs" / "thumbs" / "1-99999999.webp").is_file())

    def test_import_webp_manifest_data_url_dry_run_and_write_out(self) -> None:
        manifest = self.tmp / "thumbs.json"
        b64 = base64.b64encode(TINY_WEBP_BYTES).decode("ascii")
        manifest.write_text(json.dumps({"1-99999999": f"data:image/webp;base64,{b64}"}), encoding="utf-8")

        # Dry run without --write MUST NOT touch docs/thumbs/ or registry/lots/
        dry_out = self.tmp / "import_dry.json"
        rc_dry = thumbs.main(["--repo-root", str(self.tmp), "import-webp", "--manifest", str(manifest), "--out", str(dry_out)])
        self.assertEqual(rc_dry, 0)
        dry_rep = json.loads(dry_out.read_text(encoding="utf-8"))
        self.assertFalse(dry_rep["written"])
        self.assertEqual(dry_rep["imported_count"], 1)
        self.assertEqual(dry_rep["modified_files"], [])
        self.assertFalse((self.tmp / "docs" / "thumbs" / "1-99999999.webp").exists())
        self.assertIsNone(reg.load_all_lots(self.tmp)["1-99999999"]["media"])

        # With --write --out: writes WebP + lot card and emits exact modified_files + commit metadata
        out_path = self.tmp / "import_write.json"
        rc = thumbs.main(["--repo-root", str(self.tmp), "import-webp", "--manifest", str(manifest), "--write", "--out", str(out_path)])
        self.assertEqual(rc, 0)
        rep = json.loads(out_path.read_text(encoding="utf-8"))
        self.assertTrue(rep["written"])
        self.assertEqual(rep["imported_count"], 1)
        self.assertEqual(
            rep["modified_files"],
            ["docs/thumbs/1-99999999.webp", "registry/lots/audi-q5-2021-2024/1-99999999.md"],
        )
        self.assertEqual(rep["commit_subject"], "Thumbs import-webp: 1 local")
        self.assertIn("Imported: 1", rep["commit_body"])
        lots = reg.load_all_lots(self.tmp)
        self.assertEqual(lots["1-99999999"]["media"]["thumb_url"], "thumbs/1-99999999.webp")
        self.assertTrue((self.tmp / "docs" / "thumbs" / "1-99999999.webp").is_file())

    def test_thumbs_resolve_and_import_integrate_with_git_sync_publish_from_report(self) -> None:
        if not shutil.which("git"):
            self.skipTest("git not available")
        import contextlib
        import io
        import subprocess
        from unittest import mock
        import git_sync  # noqa: WPS433

        def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
            return subprocess.run(["git", *args], cwd=str(cwd), text=True, capture_output=True, check=True)

        origin = Path(tempfile.mkdtemp(prefix="auctioneer-thumbs-origin-"))
        scratch = Path(tempfile.mkdtemp(prefix="auctioneer-thumbs-scratch-"))
        self.addCleanup(lambda: shutil.rmtree(origin, ignore_errors=True))
        self.addCleanup(lambda: shutil.rmtree(scratch, ignore_errors=True))

        (self.tmp / ".github").mkdir(parents=True, exist_ok=True)
        shutil.copy2(REPO_ROOT / ".github" / "ownership.json", self.tmp / ".github" / "ownership.json")
        _git(origin, "init", "--bare", "-b", "main")
        _git(self.tmp, "init", "-b", "main")
        _git(self.tmp, "config", "user.name", "Test Bot")
        _git(self.tmp, "config", "user.email", "test@example.com")
        _git(self.tmp, "remote", "add", "origin", str(origin))
        _git(self.tmp, "add", ".")
        _git(self.tmp, "commit", "-m", "Initial seed")
        _git(self.tmp, "push", "-u", "origin", "main")

        # 1) `thumbs.py resolve --write --out` -> `git_sync.py publish --from-report`
        res_out = scratch / "resolve_rep.json"
        with (
            mock.patch.object(thumbs, "default_fetch_vinscan_html", return_value=(200, SAMPLE_IAAI_HTML)),
            mock.patch.object(thumbs, "default_verify_image_url", return_value=True),
        ):
            rc_res = thumbs.main([
                "--repo-root", str(self.tmp), "resolve",
                "--lots", "0-46506882", "--workers", "1", "--delay", "0",
                "--write", "--out", str(res_out),
            ])
        self.assertEqual(rc_res, 0)
        rep1 = json.loads(res_out.read_text(encoding="utf-8"))
        self.assertEqual(rep1["modified_files"], ["registry/lots/audi-q5-2021-2024/0-46506882.md"])
        self.assertEqual(rep1["commit_subject"], "Thumbs resolve: 1 external, 0 local")

        buf1 = io.StringIO()
        with contextlib.redirect_stdout(buf1):
            rc_gp1 = git_sync.main(["publish", "--zone", "core", "--repo-root", str(self.tmp), "--from-report", str(res_out)])
        self.assertEqual(rc_gp1, git_sync.EXIT_OK, buf1.getvalue())
        gp1 = json.loads(buf1.getvalue())
        self.assertTrue(gp1["committed"])
        self.assertTrue(gp1["pushed"])
        self.assertEqual(gp1["staged_files"], ["registry/lots/audi-q5-2021-2024/0-46506882.md"])

        # 2) `thumbs.py import-webp --write --out` -> `git_sync.py publish --from-report`
        manifest = scratch / "manifest.json"
        b64 = base64.b64encode(TINY_WEBP_BYTES).decode("ascii")
        manifest.write_text(json.dumps({"1-99999999": f"data:image/webp;base64,{b64}"}), encoding="utf-8")
        imp_out = scratch / "import_rep.json"
        rc_imp = thumbs.main([
            "--repo-root", str(self.tmp), "import-webp",
            "--manifest", str(manifest), "--write", "--out", str(imp_out),
        ])
        self.assertEqual(rc_imp, 0)

        buf2 = io.StringIO()
        with contextlib.redirect_stdout(buf2):
            rc_gp2 = git_sync.main(["publish", "--zone", "core", "--repo-root", str(self.tmp), "--from-report", str(imp_out)])
        self.assertEqual(rc_gp2, git_sync.EXIT_OK, buf2.getvalue())
        gp2 = json.loads(buf2.getvalue())
        self.assertTrue(gp2["committed"])
        self.assertTrue(gp2["pushed"])
        self.assertEqual(
            gp2["staged_files"],
            ["docs/thumbs/1-99999999.webp", "registry/lots/audi-q5-2021-2024/1-99999999.md"],
        )

    def test_thumbs_soc_ast_no_git_or_write_board(self) -> None:
        import ast

        src_path = REPO_ROOT / "tools" / "thumbs.py"
        source = src_path.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(src_path))

        called_names: set[str] = set()
        git_subproc_calls: list[int] = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                fn = node.func
                fname = fn.id if isinstance(fn, ast.Name) else (fn.attr if isinstance(fn, ast.Attribute) else None)
                if fname:
                    called_names.add(fname)
                if fname in ("run", "Popen", "check_output", "check_call", "call"):
                    for sub_n in ast.walk(node):
                        if isinstance(sub_n, ast.Constant) and isinstance(sub_n.value, str) and sub_n.value.strip().lower() == "git":
                            git_subproc_calls.append(getattr(node, "lineno", 0))

        self.assertNotIn("write_board", called_names)
        self.assertNotIn("render_board", called_names)
        self.assertEqual(git_subproc_calls, [], f"tools/thumbs.py must not invoke git (lines {git_subproc_calls})")
        self.assertNotIn("BOARD.md", source)

    def test_convert_raster_to_webp_via_encoder_if_available(self) -> None:
        if not (shutil.which("ffmpeg") or shutil.which("cwebp")):
            self.skipTest("no external WebP encoder (ffmpeg/cwebp) in PATH")
        # Minimal valid 2x2 binary PPM raster image
        ppm = self.tmp / "sample.ppm"
        ppm.write_bytes(b"P6\n2 2\n255\n" + bytes([255, 0, 0, 0, 255, 0, 0, 0, 255, 255, 255, 255]))
        out = self.tmp / "out.webp"
        thumbs.convert_to_webp(ppm, out, max_width=400, quality=78)
        self.assertTrue(out.is_file())
        self.assertTrue(thumbs._is_webp_bytes(out.read_bytes()))


class TestGalleryParsing(unittest.TestCase):
    def test_parse_vinscan_gallery_copart_preserves_vhrs_dedupes_and_filters_other_vin(self) -> None:
        html_doc = """<!doctype html><html><head>
        <meta name="description" content="2021 VW Tiguan, VIN 3VV2B7AX9MM026947: Copart ლოტი 79184546">
        <meta property="og:image" content="https://vinscan.ge/api/img/2021-vw-tiguan-3vv2b7ax9mm026947-1.webp?src=https%3A%2F%2Fcs.copart.com%2Fv1%2Fids%2F1226%2Faaa_hrs.jpg&amp;w=1200">
        </head><body>
        <img src="/api/img/2021-vw-tiguan-3vv2b7ax9mm026947-1.webp?src=https%3A%2F%2Fcs.copart.com%2Fv1%2Fids%2F1226%2Faaa_hrs.jpg&amp;w=264">
        <img src="/api/img/2021-vw-tiguan-3vv2b7ax9mm026947-13.webp?src=https%3A%2F%2Fcs.copart.com%2Fv1%2Fids%2F1226%2Fsticker_vhrs.jpg&amp;w=264">
        <img src="/api/img/2021-vw-tiguan-3vv2b7ax9mm026947-2.webp?src=https%3A%2F%2Fcs.copart.com%2Fv1%2Fids%2F1226%2Fbbb_hrs.jpg&amp;w=264">
        <img src="/api/img/2021-vw-tiguan-3vv2b7ax1mm999999-1.webp?src=https%3A%2F%2Fcs.copart.com%2Fv1%2Fids%2F1226%2Fsimilar_hrs.jpg&amp;w=264">
        </body></html>"""
        res = thumbs.parse_vinscan_gallery_html(
            html_doc,
            expected_vin="3VV2B7AX9MM026947",
            expected_lot_id="1-79184546",
        )
        self.assertEqual(res["status"], "ok")
        self.assertEqual([p["index"] for p in res["photos"]], [1, 2, 13])
        self.assertEqual(res["photos"][0]["urls"][0], "https://cs.copart.com/v1/ids/1226/aaa_hrs.jpg")
        self.assertEqual(res["photos"][0]["urls"][1], "https://cs.copart.com/v1/ids/1226/aaa_ful.jpg")
        self.assertIn("w=1200", res["photos"][0]["urls"][2])
        # Door sticker _vhrs.jpg is preserved untouched (not downgraded to _ful.jpg)
        self.assertEqual(res["photos"][2]["urls"][0], "https://cs.copart.com/v1/ids/1226/sticker_vhrs.jpg")

    def test_parse_vinscan_gallery_iaai_derives_highres_and_rejects_relist_mismatch(self) -> None:
        html_doc = """<!doctype html><html><head>
        <meta name="description" content="2021 VW Tiguan, VIN 3VV2B7AX8MM084760: IAAI ლოტი 46698917">
        </head><body>
        <img src="/api/img/2021-vw-tiguan-3vv2b7ax8mm084760-1.webp?src=https%3A%2F%2Fvis.iaai.com%2Fdeepzoom%3FimageKey%3D47199498~I1&amp;w=264">
        <img src="/api/img/2021-vw-tiguan-3vv2b7ax8mm084760-14.webp?src=https%3A%2F%2Fvis.iaai.com%2Fdeepzoom%3FimageKey%3D47199498~I116&amp;w=264">
        </body></html>"""
        ok = thumbs.parse_vinscan_gallery_html(
            html_doc,
            expected_vin="3VV2B7AX8MM084760",
            expected_lot_id="0-46698917",
        )
        self.assertEqual(ok["status"], "ok")
        self.assertEqual(len(ok["photos"]), 2)
        self.assertIn("width=1600", ok["photos"][1]["urls"][0])
        self.assertIn("47199498~I116", ok["photos"][1]["urls"][0])

        mismatch = thumbs.parse_vinscan_gallery_html(
            html_doc,
            expected_vin="3VV2B7AX8MM084760",
            expected_lot_id="0-99999999",
        )
        self.assertEqual(mismatch["status"], "lot_mismatch")
        self.assertEqual(mismatch["photos"], [])

    def test_parse_bid_rider_gallery_orders_carstat_and_rejects_mismatch(self) -> None:
        html_doc = """<!doctype html><html><body>
        <img src="https://i1.carstat.dev/iaai/vw/tiguan/2021/46698917/3VV2B7AX8MM084760-3-ccc.webp">
        <img src="https://i1.carstat.dev/iaai/vw/tiguan/2021/46698917/3VV2B7AX8MM084760-1-aaa.webp">
        <img src="https://i1.carstat.dev/iaai/vw/tiguan/2021/46698917/3VV2B7AX8MM084760-2-bbb.webp">
        </body></html>"""
        ok = thumbs.parse_bid_rider_gallery_html(
            html_doc,
            expected_vin="3VV2B7AX8MM084760",
            expected_lot_id="0-46698917",
        )
        self.assertEqual(ok["status"], "ok")
        self.assertEqual([p["index"] for p in ok["photos"]], [1, 2, 3])

        mismatch = thumbs.parse_bid_rider_gallery_html(
            html_doc,
            expected_vin="3VV2B7AX8MM084760",
            expected_lot_id="0-11111111",
        )
        self.assertEqual(mismatch["status"], "lot_mismatch")

    def test_detect_image_ext(self) -> None:
        self.assertEqual(thumbs.detect_image_ext(b"\xff\xd8\xff\xe0" + b"\x00" * 16), ".jpg")
        self.assertEqual(thumbs.detect_image_ext(b"\x89PNG\r\n\x1a\n" + b"\x00" * 16), ".png")
        self.assertEqual(thumbs.detect_image_ext(TINY_WEBP_BYTES), ".webp")
        self.assertIsNone(thumbs.detect_image_ext(b"<!doctype html><html>error</html>"))


if __name__ == "__main__":
    unittest.main()
