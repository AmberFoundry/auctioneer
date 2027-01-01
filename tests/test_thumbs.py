"""Unit and integration tests for tools/thumbs.py and tools/media_sources.py."""

from __future__ import annotations

import ast
import base64
import contextlib
import io
import json
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "tools"))

import media_sources as ms  # noqa: E402
import registry as reg  # noqa: E402
import thumbs  # noqa: E402


# Minimal valid 1x1 lossless WebP image (VP8L, 38 bytes)
TINY_WEBP_BYTES = base64.b64decode(
    "UklGRh4AAABXRUJQVlA4TBEAAAAvAAAAAAfQ//73v/+BiOh/AAA="
)


def _make_synthetic_vp8x_webp(width: int, height: int, *, payload_pad: int = 16) -> bytes:
    """Build a minimal syntactically valid RIFF/WEBP VP8X payload with explicit dimensions."""
    w_m1 = (width - 1).to_bytes(3, "little")
    h_m1 = (height - 1).to_bytes(3, "little")
    vp8x_body = b"\x00\x00\x00\x00" + w_m1 + h_m1
    vp8x_chunk = b"VP8X" + struct.pack("<I", len(vp8x_body)) + vp8x_body
    pad_chunk = b"JUNK" + struct.pack("<I", payload_pad) + (b"\x00" * payload_pad)
    riff_body = b"WEBP" + vp8x_chunk + pad_chunk
    return b"RIFF" + struct.pack("<I", len(riff_body)) + riff_body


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

SAMPLE_COPART_VHRS_HTML = """<!doctype html>
<html><head>
<meta name="description" content="2021 Audi Q5 e, VIN WA1E2AFY3M2125209: Copart ლოტი 78157156">
<meta property="og:image" content="https://vinscan.ge/api/img/2021-audi-q5-e-wa1e2afy3m2125209-1.webp?src=https%3A%2F%2Fcs.copart.com%2Fv1%2FAUTH_svc.pdoc00001%2Fids-c-prod-lpp%2F1126%2F183c39e7b9f04ee98c028c6f50265e45_vhrs.jpg&amp;w=1200">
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

SAMPLE_BID_RIDER_SIMILAR_HIJACK_HTML = """<!doctype html>
<html><head>
<meta property="og:image" content="https://i1.carstat.dev/copart/audi/q5/2022/99999999/WA1GAAFY1R2000111-1-abcdef123456-111122223333.webp">
</head><body>
<h1>2022 Audi Q5 WA1GAAFY1R2000111 Lot #99999999</h1>
<section class="similar-vehicles">
  <h2>Similar vehicles</h2>
  <img src="https://cs.copart.com/v1/AUTH_svc.pdoc00001/ids-c-prod-lpp/1126/wrong_similar_car_hrs.jpg">
  <img src="https://i1.carstat.dev/copart/audi/q5/2022/88888888/WA1BAAFY5M2007295-1-other.webp">
</section>
</body></html>"""


def _seed_vehicle_and_lot(
    root: Path,
    *,
    vin: str,
    lot_id: str,
    line: str = "audi-q5-2021-2024",
    auction_state: str = "upcoming",
    decision: str = "new",
    media: dict | None = None,
) -> None:
    existing_vehicles = reg.load_all_vehicles(root)
    existing_lots = reg.load_all_lots(root)
    v = existing_vehicles.get(vin) or {
        "schema_version": 3,
        "entity": "vehicle",
        "vin": vin,
        "line": line,
        "vehicle": {
            "make": "Audi",
            "model": "Q5",
            "year": 2022,
            "manufacture_year": None,
            "manufacture_date_raw": None,
            "trim": "Premium Plus",
            "engine": "45 TFSI",
            "body": "SUV",
            "drive": "AWD",
            "confirmed_packages": [],
            "window_sticker_source": None,
            "first_seen_at": "2026-12-26T00:00:00Z",
        },
        "provenance": {},
        "external_history_rounds": [],
    }
    l = {
        "schema_version": 3,
        "entity": "lot",
        "lot_id": lot_id,
        "vin": vin,
        "line": line,
        "platform": "IAAI" if lot_id.startswith("0-") else "Copart",
        "url": f"https://bid.cars/en/lot/{lot_id}",
        "first_seen_at": "2026-12-26T00:00:00Z",
        "last_seen_at": "2026-12-26T00:00:00Z",
        "first_snapshot": f"snapshots/{line}/2026-12-26T0000Z.csv",
        "auction_state": auction_state,
        "decision": decision,
        "decision_reason": None,
        "decision_at": None,
        "v_limit_usd": None,
        "counteroffer_usd": None,
        "listing": {
            "mileage_k": 20,
            "mileage_conf": 100,
            "odometer_status": "Actual",
            "seller": "Geico",
            "seller_approved": True,
            "seller_status": "insurer",
            "sale_doc": "Salvage (OH)",
            "export_ok": True,
            "location": "Columbus (OH)",
            "damage": "Front end",
            "secondary_damage": None,
            "secondary_checked": True,
            "vehicle_status": "Run and Drive",
            "airbags": "Intact",
            "keys": "Present",
            "est_min_usd": 12000,
            "est_max_usd": 17000,
            "auction_start_gmt": "2026-12-29 15:00",
            "current_bid_usd": 0,
            "buy_now_usd": None,
            "open_questions": [],
        },
        "media": media,
        "history": None,
        "repair": None,
        "value": None,
    }
    siblings = [x for x in existing_lots.values() if x["vin"] == vin and x["lot_id"] != lot_id] + [l]
    reg.save_vehicle_card(root, v, siblings)
    reg.save_lot_card(root, l, v, sibling_lots=siblings)


class TestMediaSourcesParsingAndSecurity(unittest.TestCase):
    def test_parse_iaai_derives_resizer_and_vinscan_fallback(self) -> None:
        res = ms.parse_vinscan_html(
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

    def test_parse_copart_normalizes_hrs_and_vhrs_to_ful_jpg(self) -> None:
        expected_url = (
            "https://cs.copart.com/v1/AUTH_svc.pdoc00001/ids-c-prod-lpp/1126/"
            "183c39e7b9f04ee98c028c6f50265e45_ful.jpg"
        )
        for sample in (SAMPLE_COPART_HTML, SAMPLE_COPART_VHRS_HTML):
            res = ms.parse_vinscan_html(
                sample,
                expected_vin="WA1E2AFY3M2125209",
                expected_lot_id="1-78157156",
            )
            self.assertEqual(res["status"], "ok")
            self.assertEqual(res["thumb_url"], expected_url)
            self.assertTrue(res["thumb_fallback_url"].startswith("https://vinscan.ge/api/img/"))
            self.assertIn("w=400", res["thumb_fallback_url"])

    def test_parse_rejects_relist_lot_mismatch_vin_mismatch_and_substring_lot_id(self) -> None:
        res = ms.parse_vinscan_html(
            SAMPLE_IAAI_HTML,
            expected_vin="WA1EAAFY8N2064749",
            expected_lot_id="0-99999999",
        )
        self.assertEqual(res["status"], "lot_mismatch")
        self.assertEqual(res["found_lot_id"], "0-46506882")
        self.assertIsNone(res["thumb_url"])

        res_vin = ms.parse_vinscan_html(
            SAMPLE_IAAI_HTML,
            expected_vin="WA1GAAFY0R2000001",
            expected_lot_id="0-46506882",
        )
        self.assertEqual(res_vin["status"], "vin_mismatch")

        res_empty = ms.parse_vinscan_html(
            SAMPLE_EMPTY_HTML,
            expected_vin="WA1GAAFY0R2000001",
            expected_lot_id="0-46506882",
        )
        self.assertEqual(res_empty["status"], "not_found")

        res_skel = ms.parse_vinscan_html(
            SAMPLE_SKELETON_HTML,
            expected_vin="WA1GAAFY0R2000001",
            expected_lot_id="0-46506882",
        )
        self.assertEqual(res_skel["status"], "skeleton_or_rate_limited")

        # Substring lot number (`46506882` inside `1465068829`) must NOT confirm lot_id
        substr_html = """<!doctype html><html><head>
        <meta property="og:image" content="https://vinscan.ge/api/img/2022-audi-q5-wa1eaafy8n2064749-1.webp?src=https%3A%2F%2Fvis.iaai.com%2Fdeepzoom%3FimageKey%3D47007303&amp;w=1200">
        </head><body>Order ref 1465068829</body></html>"""
        res_sub = ms.parse_vinscan_html(
            substr_html,
            expected_vin="WA1EAAFY8N2064749",
            expected_lot_id="0-46506882",
        )
        self.assertEqual(res_sub["status"], "lot_unconfirmed")

    def test_bid_rider_secondary_source_lot_mismatch_and_similar_vehicles_guard(self) -> None:
        ok = ms.parse_bid_rider_html(
            SAMPLE_BID_RIDER_HTML,
            expected_vin="3VV4B7AX2MM155900",
            expected_lot_id="1-75455756",
        )
        self.assertEqual(ok["status"], "ok")
        self.assertEqual(
            ok["thumb_url"],
            "https://cs.copart.com/v1/AUTH_svc.pdoc00001/ids-c-prod-lpp/1126/e8c4508cfe274afba0abd4ed6b2ccd6c_ful.jpg",
        )

        mis = ms.parse_bid_rider_html(
            SAMPLE_BID_RIDER_HTML,
            expected_vin="3VV4B7AX2MM155900",
            expected_lot_id="1-88888888",
        )
        self.assertEqual(mis["status"], "lot_mismatch")

        # Similar vehicles section must NOT hijack the primary lot thumbnail!
        guarded = ms.parse_bid_rider_html(
            SAMPLE_BID_RIDER_SIMILAR_HIJACK_HTML,
            expected_vin="WA1GAAFY1R2000111",
            expected_lot_id="1-99999999",
        )
        self.assertEqual(guarded["status"], "download_fallback_only")
        self.assertIsNone(guarded["thumb_url"])
        self.assertIn("WA1GAAFY1R2000111", guarded["download_url"])

        # Same guard on gallery parser
        guarded_gal = ms.parse_bid_rider_gallery_html(
            SAMPLE_BID_RIDER_SIMILAR_HIJACK_HTML,
            expected_vin="WA1GAAFY1R2000111",
            expected_lot_id="1-99999999",
        )
        self.assertEqual(guarded_gal["status"], "ok")
        self.assertEqual(len(guarded_gal["photos"]), 1)
        self.assertNotIn("wrong_similar_car", guarded_gal["photos"][0]["urls"][0])

    def test_resolve_cascade_network_error_falls_back_to_bid_rider_and_surfaces_br_error(self) -> None:
        # VinScan network error MUST still try Bid Rider!
        res_ok = thumbs.resolve_lot_thumb(
            "1-75455756",
            "3VV4B7AX2MM155900",
            verify=True,
            fetcher=lambda _v: (_ for _ in ()).throw(TimeoutError("vinscan timed out")),
            bid_rider_fetcher=lambda _v: (200, SAMPLE_BID_RIDER_HTML),
            verifier=lambda _u: True,
        )
        self.assertEqual(res_ok["status"], "ok")
        self.assertEqual(res_ok["source"], "bid_rider")
        self.assertTrue(res_ok["thumb_url"].endswith("_ful.jpg"))

        # When Bid Rider also fails, its error MUST NOT be swallowed!
        res_both_fail = thumbs.resolve_lot_thumb(
            "1-75455756",
            "3VV4B7AX2MM155900",
            verify=True,
            fetcher=lambda _v: (503, "down"),
            bid_rider_fetcher=lambda _v: (_ for _ in ()).throw(ConnectionError("br reset")),
            verifier=lambda _u: True,
        )
        self.assertEqual(res_both_fail["status"], "http_error")
        self.assertEqual(res_both_fail["bid_rider_status"], "network_error")
        self.assertIn("br reset", res_both_fail["bid_rider_reason"])
        self.assertIn("br reset", res_both_fail["reason"])

    def test_resolve_promotes_vinscan_fallback_when_upstream_expired(self) -> None:
        res = thumbs.resolve_lot_thumb(
            "0-46506882",
            "WA1EAAFY8N2064749",
            verify=True,
            fetcher=lambda _v: (200, SAMPLE_IAAI_HTML),
            verifier=lambda u: u.startswith("https://vinscan.ge/"),
        )
        self.assertEqual(res["status"], "ok")
        self.assertTrue(res["thumb_url"].startswith("https://vinscan.ge/api/img/"))
        self.assertIsNone(res["thumb_fallback_url"])
        self.assertTrue(res.get("promoted_fallback"))

    def test_verify_image_url_blocks_csp_redirect_zero_length_and_fake_html(self) -> None:
        class _FakeResp:
            def __init__(self, status: int, ctype: str, body: bytes, final_url: str, cl: str | None = None) -> None:
                self.status = status
                self.headers = {"Content-Type": ctype}
                if cl is not None:
                    self.headers["Content-Length"] = cl
                self._body = body
                self._final_url = final_url

            def geturl(self) -> str:
                return self._final_url

            def read(self, n: int = -1) -> bytes:
                return self._body[:n] if n >= 0 else self._body

            def __enter__(self) -> "_FakeResp":
                return self

            def __exit__(self, *args) -> None:
                return None

        # 1) Redirect to disallowed host (CSP mismatch) -> False
        evil_opener = mock.MagicMock()
        evil_opener.open.return_value = _FakeResp(
            200, "image/jpeg", b"\xff\xd8\xff\xe0" + b"\x00" * 16, "https://evil.example.com/pic.jpg",
        )
        with mock.patch.object(ms, "_build_safe_opener", return_value=evil_opener):
            self.assertFalse(ms.default_verify_image_url("https://cs.copart.com/v1/abc_ful.jpg"))

        # 2) Content-Length: 0 on HEAD -> False
        zero_opener = mock.MagicMock()
        zero_opener.open.return_value = _FakeResp(
            200, "image/jpeg", b"", "https://cs.copart.com/v1/abc_ful.jpg", cl="0",
        )
        with mock.patch.object(ms, "_build_safe_opener", return_value=zero_opener):
            self.assertFalse(ms.default_verify_image_url("https://cs.copart.com/v1/abc_ful.jpg"))

        # 3) HEAD 405 -> Range GET returns HTML despite image/jpeg Content-Type -> False
        html_opener = mock.MagicMock()
        html_opener.open.side_effect = [
            urllib.error.HTTPError("https://cs.copart.com/v1/abc_ful.jpg", 405, "Method Not Allowed", {}, None),
            _FakeResp(206, "image/jpeg", b"<!doctype html><html>error</html>", "https://cs.copart.com/v1/abc_ful.jpg"),
        ]
        with mock.patch.object(ms, "_build_safe_opener", return_value=html_opener):
            self.assertFalse(ms.default_verify_image_url("https://cs.copart.com/v1/abc_ful.jpg"))

        # 4) HEAD 405 -> Range GET returns real JPEG magic bytes on allowed host -> True
        ok_opener = mock.MagicMock()
        ok_opener.open.side_effect = [
            urllib.error.HTTPError("https://cs.copart.com/v1/abc_ful.jpg", 405, "Method Not Allowed", {}, None),
            _FakeResp(206, "image/jpeg", b"\xff\xd8\xff\xe0" + b"\x00" * 20, "https://cs.copart.com/v1/abc_ful.jpg"),
        ]
        with mock.patch.object(ms, "_build_safe_opener", return_value=ok_opener):
            self.assertTrue(ms.default_verify_image_url("https://cs.copart.com/v1/abc_ful.jpg"))

        # 5) Disallowed input URL rejected before network; tri-state probe distinguishes 404 vs 503/timeout
        self.assertFalse(ms.default_verify_image_url("https://evil.example.com/x.jpg"))
        self.assertFalse(ms.default_verify_image_url("http://cs.copart.com/v1/abc_ful.jpg"))
        self.assertEqual(ms.probe_image_url("https://evil.example.com/x.jpg"), "missing")

        err404 = mock.MagicMock()
        err404.open.side_effect = urllib.error.HTTPError("https://vis.iaai.com/resizer?imageKeys=a", 404, "Not Found", {}, None)
        with mock.patch.object(ms, "_build_safe_opener", return_value=err404):
            self.assertEqual(ms.probe_image_url("https://vis.iaai.com/resizer?imageKeys=a"), "missing")

        err503 = mock.MagicMock()
        err503.open.side_effect = urllib.error.HTTPError("https://vis.iaai.com/resizer?imageKeys=a", 503, "Unavailable", {}, None)
        with mock.patch.object(ms, "_build_safe_opener", return_value=err503):
            self.assertEqual(ms.probe_image_url("https://vis.iaai.com/resizer?imageKeys=a"), "transient_error")

        err_to = mock.MagicMock()
        err_to.open.side_effect = TimeoutError("timed out")
        with mock.patch.object(ms, "_build_safe_opener", return_value=err_to):
            self.assertEqual(ms.probe_image_url("https://vis.iaai.com/resizer?imageKeys=a"), "transient_error")

    def test_validate_thumb_ref_and_lot_media_gatekeeper(self) -> None:
        self.assertIsNone(reg.validate_thumb_ref(None))
        self.assertIsNone(reg.validate_thumb_ref("https://vis.iaai.com/resizer?imageKeys=abc&width=400&height=300", expected_lot_id="0-46506882"))
        self.assertIsNone(reg.validate_thumb_ref("https://cs.copart.com/v1/abc_ful.jpg", expected_lot_id="1-78157156"))
        self.assertIsNone(reg.validate_thumb_ref("https://vinscan.ge/api/img/test.webp?src=x&w=400", expected_lot_id="0-46506882"))
        self.assertIsNone(reg.validate_thumb_ref("thumbs/0-46506882.webp", expected_lot_id="0-46506882"))

        # Allowlist, scheme, path, control chars, lot_id & platform mismatches
        self.assertIsNotNone(reg.validate_thumb_ref("https://evil.example.com/x.jpg"))
        self.assertIsNotNone(reg.validate_thumb_ref("http://vis.iaai.com/x.jpg"))
        self.assertIsNotNone(reg.validate_thumb_ref("https://cs.copart.com/"))
        self.assertIsNotNone(reg.validate_thumb_ref("../secret.webp"))
        self.assertIsNotNone(reg.validate_thumb_ref("thumbs/not-a-lot.jpg"))
        self.assertIsNotNone(reg.validate_thumb_ref("thumbs/1-99999999.webp", expected_lot_id="0-46506882"))
        self.assertIsNotNone(reg.validate_thumb_ref("https://cs.copart.com/v1/abc_ful.jpg", expected_lot_id="0-46506882"))
        self.assertIsNotNone(reg.validate_thumb_ref("https://vis.iaai.com/resizer?imageKeys=abc", expected_lot_id="1-78157156"))

        # Gatekeeper `apply_lot_media` rejects invalid blocks before mutating lot
        lot = {"lot_id": "0-46506882", "media": None}
        with self.assertRaises(ValueError):
            reg.apply_lot_media(lot, thumb_url="https://cs.copart.com/v1/wrong_platform_ful.jpg", source="vinscan", resolved_at="2027-01-02T00:00:00Z")
        self.assertIsNone(lot["media"])

        with self.assertRaises(ValueError):
            reg.apply_lot_media(lot, thumb_url="thumbs/0-46506882.webp", source="vinscan", resolved_at="2027-01-02T00:00:00Z")
        with self.assertRaises(ValueError):
            reg.apply_lot_media(lot, thumb_url="thumbs/0-46506882.webp", thumb_fallback_url="https://vinscan.ge/api/img/x.webp?w=400", source="local_webp", resolved_at="2027-01-02T00:00:00Z")
        with self.assertRaises(ValueError):
            reg.apply_lot_media(lot, thumb_url="https://vis.iaai.com/resizer?imageKeys=a", source="vinscan", resolved_at="not-a-date")

        # Idempotent second call preserves original resolved_at and returns False
        changed1 = reg.apply_lot_media(
            lot,
            thumb_url="https://vis.iaai.com/resizer?imageKeys=a&width=400&height=300",
            thumb_fallback_url="https://vinscan.ge/api/img/a.webp?src=x&w=400",
            source="vinscan",
            resolved_at="2027-01-01T10:00:00Z",
        )
        self.assertTrue(changed1)
        changed2 = reg.apply_lot_media(
            lot,
            thumb_url="https://vis.iaai.com/resizer?imageKeys=a&width=400&height=300",
            thumb_fallback_url="https://vinscan.ge/api/img/a.webp?src=x&w=400",
            source="vinscan",
            resolved_at="2027-01-02T10:00:00Z",
        )
        self.assertFalse(changed2)
        self.assertEqual(lot["media"]["resolved_at"], "2027-01-01T10:00:00Z")

    def test_webp_dimensions_and_size_guards(self) -> None:
        self.assertEqual(reg.read_webp_dimensions(TINY_WEBP_BYTES), (1, 1))
        big_w = _make_synthetic_vp8x_webp(800, 600)
        self.assertEqual(reg.read_webp_dimensions(big_w), (800, 600))
        self.assertTrue(len(big_w) < 60_000)

        # Even if < 60 KB, an 800x600 WebP MUST NOT bypass max_width=400 when no encoder exists!
        b64_big = base64.b64encode(big_w).decode("ascii")
        with (
            mock.patch.object(thumbs, "_encode_via_ffmpeg", return_value=None),
            mock.patch.object(thumbs, "_encode_via_cwebp", return_value=None),
            mock.patch.object(thumbs, "_encode_via_pillow", return_value=None),
        ):
            with self.assertRaises(RuntimeError):
                thumbs.encode_local_webp_from_source("1-99999999", f"data:image/webp;base64,{b64_big}", max_width=400)

        # Oversized >100 KB WebP also rejected when no encoder exists
        huge_w = _make_synthetic_vp8x_webp(300, 200, payload_pad=reg.MAX_LOCAL_THUMB_BYTES + 100)
        b64_huge = base64.b64encode(huge_w).decode("ascii")
        with (
            mock.patch.object(thumbs, "_encode_via_ffmpeg", return_value=None),
            mock.patch.object(thumbs, "_encode_via_cwebp", return_value=None),
            mock.patch.object(thumbs, "_encode_via_pillow", return_value=None),
        ):
            with self.assertRaises(RuntimeError):
                thumbs.encode_local_webp_from_source("1-99999999", f"data:image/webp;base64,{b64_huge}", max_width=400)

        # Disallowed data URL subtype (svg+xml) and HTML disguised as image/jpeg rejected!
        with self.assertRaises(ValueError):
            thumbs.encode_local_webp_from_source("1-99999999", "data:image/svg+xml;base64,PHN2Zz48L3N2Zz4=")
        html_b64 = base64.b64encode(b"<!doctype html><html>not an image</html>").decode("ascii")
        with self.assertRaises(ValueError):
            thumbs.encode_local_webp_from_source("1-99999999", f"data:image/jpeg;base64,{html_b64}")


class TestRegistryBackfillAtomicAndCli(unittest.TestCase):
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
        _seed_vehicle_and_lot(self.tmp, vin="WA1EAAFY8N2064749", lot_id="0-46506882")
        _seed_vehicle_and_lot(self.tmp, vin="WA1GAAFY1R2000111", lot_id="1-99999999")

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _assert_resolve_report_shape(self, rep: dict) -> None:
        expected_keys = {
            "status", "selected_count", "resolved_count", "fallback_local_count",
            "missing_count", "written", "resolved", "fallback_local", "missing",
            "modified_files", "commit_subject", "commit_body",
        }
        self.assertEqual(set(rep.keys()), expected_keys)
        self.assertEqual(rep["status"], "ok")
        self.assertIsInstance(rep["written"], bool)
        self.assertIsInstance(rep["modified_files"], list)
        self.assertTrue(isinstance(rep["commit_subject"], str) and rep["commit_subject"])
        self.assertIsInstance(rep["commit_body"], str)

    def _assert_import_report_shape(self, rep: dict) -> None:
        expected_keys = {
            "status", "written", "imported_count", "imported", "skipped",
            "modified_files", "commit_subject", "commit_body",
        }
        self.assertEqual(set(rep.keys()), expected_keys)
        self.assertEqual(rep["status"], "ok")
        self.assertIsInstance(rep["written"], bool)
        self.assertIsInstance(rep["modified_files"], list)

    def _assert_audit_report_shape(self, rep: dict) -> None:
        expected_keys = {"status", "counts", "errors_count", "warnings_count", "errors", "warnings"}
        self.assertTrue(expected_keys.issubset(set(rep.keys())))
        self.assertEqual(set(rep["counts"].keys()), {"total_lots", "external", "local_webp", "missing"})

    def test_resolve_with_local_webp_fallback_idempotency_orphan_cleanup_and_audit(self) -> None:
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
        self._assert_resolve_report_shape(rep)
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

        lots = reg.load_all_lots(self.tmp)
        orig_ts = lots["0-46506882"]["media"]["resolved_at"]
        self.assertTrue(lots["0-46506882"]["media"]["thumb_url"].startswith("https://vis.iaai.com/resizer?"))
        self.assertEqual(lots["1-99999999"]["media"]["thumb_url"], "thumbs/1-99999999.webp")
        self.assertEqual(lots["1-99999999"]["media"]["source"], "local_webp")

        # Repeat --refresh with identical URL -> IDEMPOTENT (zero modified_files, resolved_at unchanged!)
        rep_idem = thumbs.resolve_registry_thumbs(
            self.tmp,
            lot_ids=["0-46506882"],
            refresh=True,
            verify=True,
            workers=1,
            delay=0.0,
            write=True,
            fetcher=fake_fetch,
            bid_rider_fetcher=lambda _v: (404, ""),
            verifier=lambda _u: True,
        )
        self.assertEqual(rep_idem["modified_files"], [])
        self.assertEqual(reg.load_all_lots(self.tmp)["0-46506882"]["media"]["resolved_at"], orig_ts)

        # Transient failure on --refresh MUST NOT degrade live external URL even if stale local webp exists!
        stale_w = self.tmp / "docs" / "thumbs" / "0-46506882.webp"
        stale_w.write_bytes(TINY_WEBP_BYTES)
        rep_trans = thumbs.resolve_registry_thumbs(
            self.tmp,
            lot_ids=["0-46506882"],
            refresh=True,
            verify=True,
            workers=1,
            delay=0.0,
            write=True,
            fetcher=lambda _v: (429, "rate limited"),
            bid_rider_fetcher=lambda _v: (503, "down"),
            verifier=lambda _u: True,
        )
        self.assertEqual(rep_trans["modified_files"], [])
        self.assertTrue(rep_trans["missing"][0].get("preserved_existing"))
        self.assertTrue(reg.load_all_lots(self.tmp)["0-46506882"]["media"]["thumb_url"].startswith("https://vis.iaai.com/"))
        stale_w.unlink()

        # Transition local_webp -> external automatically deletes orphan docs/thumbs/1-99999999.webp!
        copart_for_999 = """<!doctype html><html><head>
        <meta name="description" content="2022 Audi Q5, VIN WA1GAAFY1R2000111: Copart ლოტი 99999999">
        <meta property="og:image" content="https://vinscan.ge/api/img/2022-audi-q5-wa1gaafy1r2000111-1.webp?src=https%3A%2F%2Fcs.copart.com%2Fv1%2Fids%2Fabc_hrs.jpg&amp;w=1200">
        </head><body>ok</body></html>"""
        rep_upgrade = thumbs.resolve_registry_thumbs(
            self.tmp,
            lot_ids=["1-99999999"],
            refresh=True,
            verify=True,
            workers=1,
            delay=0.0,
            write=True,
            fetcher=lambda _v: (200, copart_for_999),
            bid_rider_fetcher=lambda _v: (404, ""),
            verifier=lambda _u: True,
        )
        self.assertFalse((self.tmp / "docs" / "thumbs" / "1-99999999.webp").exists())
        self.assertIn("docs/thumbs/1-99999999.webp", rep_upgrade["modified_files"])
        self.assertIn("registry/lots/audi-q5-2021-2024/1-99999999.md", rep_upgrade["modified_files"])

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            self.assertEqual(thumbs.main(["--repo-root", str(self.tmp), "audit"]), 0)
        self._assert_audit_report_shape(json.loads(buf.getvalue()))
        self.assertEqual(reg.main(["--repo-root", str(self.tmp), "audit"]), 0)

    def test_selection_defaults_keep_won_skip_sold_delisted_rejected_and_bypass_on_lots(self) -> None:
        _seed_vehicle_and_lot(self.tmp, vin="WA1AAAFY1R2000001", lot_id="0-50000001", auction_state="won", decision="bidding")
        _seed_vehicle_and_lot(self.tmp, vin="WA1AAAFY2R2000002", lot_id="0-50000002", auction_state="sold", decision="new")
        _seed_vehicle_and_lot(self.tmp, vin="WA1AAAFY3R2000003", lot_id="0-50000003", auction_state="delisted", decision="new")
        _seed_vehicle_and_lot(self.tmp, vin="WA1AAAFY4R2000004", lot_id="0-50000004", auction_state="upcoming", decision="rejected")

        # Default: selects upcoming + won (skips sold, delisted, rejected)
        rep_def = thumbs.resolve_registry_thumbs(
            self.tmp, workers=1, delay=0.0, write=False,
            fetcher=lambda _v: (404, ""), bid_rider_fetcher=lambda _v: (404, ""),
        )
        sel_def = {m["lot_id"] for m in rep_def["missing"]}
        self.assertEqual(sel_def, {"0-46506882", "1-99999999", "0-50000001"})

        # --active-only: also skips won
        rep_act = thumbs.resolve_registry_thumbs(
            self.tmp, active_only=True, workers=1, delay=0.0, write=False,
            fetcher=lambda _v: (404, ""), bid_rider_fetcher=lambda _v: (404, ""),
        )
        self.assertEqual({m["lot_id"] for m in rep_act["missing"]}, {"0-46506882", "1-99999999"})

        # --include-final: includes all 6 lots
        rep_all = thumbs.resolve_registry_thumbs(
            self.tmp, include_final=True, workers=1, delay=0.0, write=False,
            fetcher=lambda _v: (404, ""), bid_rider_fetcher=lambda _v: (404, ""),
        )
        self.assertEqual(rep_all["selected_count"], 6)

        # Explicit --lots bypasses default sold/delisted/rejected filter!
        rep_explicit = thumbs.resolve_registry_thumbs(
            self.tmp, lot_ids=["0-50000002", "0-50000003", "0-50000004"], workers=1, delay=0.0, write=False,
            fetcher=lambda _v: (404, ""), bid_rider_fetcher=lambda _v: (404, ""),
        )
        self.assertEqual(rep_explicit["selected_count"], 3)

        # Unknown --lots fails closed
        with self.assertRaises(ValueError):
            thumbs.resolve_registry_thumbs(self.tmp, lot_ids=["0-99999999"], workers=1, delay=0.0)

        # Mutually exclusive --include-final + --active-only fails closed
        with self.assertRaises(ValueError):
            thumbs.resolve_registry_thumbs(self.tmp, include_final=True, active_only=True, workers=1, delay=0.0)

    def test_vin_html_cache_dedupes_relists_and_circuit_breaker_trips(self) -> None:
        # Relist: second lot for same VIN WA1EAAFY8N2064749 -> VinScan fetched ONLY ONCE!
        _seed_vehicle_and_lot(self.tmp, vin="WA1EAAFY8N2064749", lot_id="0-46506883")
        vs_calls: list[str] = []

        def count_vs(vin: str) -> tuple[int, str]:
            vs_calls.append(vin)
            return 200, SAMPLE_IAAI_HTML

        thumbs.resolve_registry_thumbs(
            self.tmp,
            lot_ids=["0-46506882", "0-46506883"],
            workers=1,
            delay=0.0,
            write=False,
            fetcher=count_vs,
            bid_rider_fetcher=lambda _v: (404, ""),
            verifier=lambda _u: True,
        )
        self.assertEqual(vs_calls, ["WA1EAAFY8N2064749"])

        # Persistent outage: trips after 2 calls, makes 1 half-open probe after cooldown, skips the rest
        _seed_vehicle_and_lot(self.tmp, vin="WA1AAAFY5R2000005", lot_id="0-50000005")
        _seed_vehicle_and_lot(self.tmp, vin="WA1AAAFY6R2000006", lot_id="0-50000006")
        cb_calls: list[str] = []

        def rate_limited_vs(vin: str) -> tuple[int, str]:
            cb_calls.append(vin)
            return 200, SAMPLE_SKELETON_HTML

        rep_cb = thumbs.resolve_registry_thumbs(
            self.tmp,
            lot_ids=["0-46506882", "1-99999999", "0-50000005", "0-50000006"],
            workers=1,
            delay=0.0,
            circuit_threshold=2,
            circuit_cooldown=0.02,
            write=False,
            fetcher=rate_limited_vs,
            bid_rider_fetcher=lambda _v: (404, ""),
        )
        self.assertEqual(len(cb_calls), 3)
        self.assertEqual(rep_cb["status"], "transient_error")
        statuses = [m["status"] for m in rep_cb["missing"]]
        self.assertEqual(statuses.count("circuit_open"), 1)

    def test_atomic_rollback_on_oserror_in_resolve_and_import_webp(self) -> None:
        # 1) import-webp rollback when 2nd write fails with OSError
        b64 = base64.b64encode(TINY_WEBP_BYTES).decode("ascii")
        manifest = self.tmp / "manifest.json"
        manifest.write_text(
            json.dumps({
                "0-46506882": f"data:image/webp;base64,{b64}",
                "1-99999999": f"data:image/webp;base64,{b64}",
            }),
            encoding="utf-8",
        )
        lot0_path = self.tmp / "registry" / "lots" / "audi-q5-2021-2024" / "0-46506882.md"
        lot1_path = self.tmp / "registry" / "lots" / "audi-q5-2021-2024" / "1-99999999.md"
        orig0 = lot0_path.read_bytes()
        orig1 = lot1_path.read_bytes()

        real_write_bytes = Path.write_bytes
        write_calls = 0

        def flaky_write_bytes(self_p: Path, data: bytes) -> int:
            nonlocal write_calls
            write_calls += 1
            if write_calls == 3:
                raise OSError("Simulated disk full on 3rd file write")
            return real_write_bytes(self_p, data)

        with mock.patch.object(Path, "write_bytes", flaky_write_bytes):
            rc = thumbs.main(["--repo-root", str(self.tmp), "import-webp", "--manifest", str(manifest), "--write"])
        self.assertEqual(rc, thumbs.EXIT_ERROR)
        # Every previously written file & newly created docs/thumbs/ dir MUST be rolled back!
        self.assertEqual(lot0_path.read_bytes(), orig0)
        self.assertEqual(lot1_path.read_bytes(), orig1)
        self.assertFalse((self.tmp / "docs" / "thumbs" / "0-46506882.webp").exists())
        self.assertFalse((self.tmp / "docs" / "thumbs" / "1-99999999.webp").exists())
        self.assertFalse((self.tmp / "docs" / "thumbs").exists())

        # 2) Corrupt file in --fallback-dir does NOT crash resolve batch; valid lot still succeeds
        fb_dir = self.tmp / "fb_bad"
        fb_dir.mkdir()
        (fb_dir / "1-99999999.jpg").write_bytes(b"<!doctype html><html>corrupt</html>")
        rep = thumbs.resolve_registry_thumbs(
            self.tmp,
            workers=1,
            delay=0.0,
            fallback_dir=fb_dir,
            write=True,
            fetcher=lambda v: (200, SAMPLE_IAAI_HTML) if v == "WA1EAAFY8N2064749" else (404, ""),
            bid_rider_fetcher=lambda _v: (404, ""),
            verifier=lambda _u: True,
        )
        self.assertEqual(rep["resolved_count"], 1)
        self.assertEqual(rep["missing_count"], 1)
        self.assertIn("Fallback file conversion failed", rep["missing"][0]["reason"])

    def test_auto_download_archive_image_and_reject_html_even_in_dry_run(self) -> None:
        # HTML response from carstat.dev is rejected even in dry-run (not counted as fallback_local!)
        rep_bad = thumbs.resolve_registry_thumbs(
            self.tmp,
            lot_ids=["1-99999999"],
            verify=True,
            workers=1,
            delay=0.0,
            write=False,
            fetcher=lambda _v: (404, SAMPLE_EMPTY_HTML),
            bid_rider_fetcher=lambda _v: (200, SAMPLE_BID_RIDER_ARCHIVE_ONLY_HTML),
            verifier=lambda _u: False,
            bytes_fetcher=lambda _u: b"<html>Cloudflare block</html>",
        )
        self.assertEqual(rep_bad["fallback_local_count"], 0)
        self.assertEqual(rep_bad["missing_count"], 1)

        # Valid WebP archive image downloads cleanly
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

    def test_import_webp_manifest_dry_run_validation_idempotency_and_cli_errors(self) -> None:
        manifest = self.tmp / "thumbs.json"
        b64 = base64.b64encode(TINY_WEBP_BYTES).decode("ascii")
        manifest.write_text(json.dumps({"1-99999999": f"data:image/webp;base64,{b64}"}), encoding="utf-8")

        # Dry run without --write MUST NOT touch docs/thumbs/ or registry/lots/
        dry_out = self.tmp / "import_dry.json"
        rc_dry = thumbs.main(["--repo-root", str(self.tmp), "import-webp", "--manifest", str(manifest), "--out", str(dry_out)])
        self.assertEqual(rc_dry, 0)
        dry_rep = json.loads(dry_out.read_text(encoding="utf-8"))
        self._assert_import_report_shape(dry_rep)
        self.assertFalse(dry_rep["written"])
        self.assertEqual(dry_rep["imported_count"], 1)
        self.assertEqual(dry_rep["modified_files"], [])
        self.assertFalse((self.tmp / "docs" / "thumbs" / "1-99999999.webp").exists())
        self.assertIsNone(reg.load_all_lots(self.tmp)["1-99999999"]["media"])

        # Dry run rejects HTML disguised as JPEG base64!
        bad_manifest = self.tmp / "bad_manifest.json"
        bad_b64 = base64.b64encode(b"<!doctype html><html>404</html>").decode("ascii")
        bad_manifest.write_text(json.dumps({"1-99999999": f"data:image/jpeg;base64,{bad_b64}"}), encoding="utf-8")
        self.assertEqual(
            thumbs.main(["--repo-root", str(self.tmp), "import-webp", "--manifest", str(bad_manifest)]),
            thumbs.EXIT_ERROR,
        )

        # CLI argument validation: --lot without --image, unknown --lot, invalid --quality
        self.assertEqual(thumbs.main(["--repo-root", str(self.tmp), "import-webp", "--lot", "1-99999999"]), thumbs.EXIT_ERROR)
        img_f = self.tmp / "ok.webp"
        img_f.write_bytes(TINY_WEBP_BYTES)
        self.assertEqual(
            thumbs.main(["--repo-root", str(self.tmp), "import-webp", "--lot", "0-12345678", "--image", str(img_f)]),
            thumbs.EXIT_ERROR,
        )
        self.assertEqual(
            thumbs.main(["--repo-root", str(self.tmp), "import-webp", "--manifest", str(manifest), "--quality", "150"]),
            thumbs.EXIT_ERROR,
        )

        # Write mode + idempotent repeat write
        out_path = self.tmp / "import_write.json"
        self.assertEqual(
            thumbs.main(["--repo-root", str(self.tmp), "import-webp", "--manifest", str(manifest), "--write", "--out", str(out_path)]),
            0,
        )
        rep = json.loads(out_path.read_text(encoding="utf-8"))
        self._assert_import_report_shape(rep)
        self.assertEqual(
            rep["modified_files"],
            ["docs/thumbs/1-99999999.webp", "registry/lots/audi-q5-2021-2024/1-99999999.md"],
        )
        orig_ts = reg.load_all_lots(self.tmp)["1-99999999"]["media"]["resolved_at"]

        out_repeat = self.tmp / "import_repeat.json"
        self.assertEqual(
            thumbs.main(["--repo-root", str(self.tmp), "import-webp", "--manifest", str(manifest), "--write", "--out", str(out_repeat)]),
            0,
        )
        rep2 = json.loads(out_repeat.read_text(encoding="utf-8"))
        self.assertEqual(rep2["modified_files"], [])
        self.assertEqual(reg.load_all_lots(self.tmp)["1-99999999"]["media"]["resolved_at"], orig_ts)

    def test_audit_parity_stray_files_corrupt_webp_and_prune_orphans(self) -> None:
        thumbs_dir = self.tmp / "docs" / "thumbs"
        thumbs_dir.mkdir(parents=True, exist_ok=True)

        # 1) Stray non-WebP file in docs/thumbs/ MUST fail BOTH audits (pages.yml deploys docs/!)
        stray = thumbs_dir / "evil.html"
        stray.write_text("<script>alert(1)</script>", encoding="utf-8")
        self.assertEqual(thumbs.main(["--repo-root", str(self.tmp), "audit"]), thumbs.EXIT_AUDIT_FAIL)
        self.assertEqual(reg.main(["--repo-root", str(self.tmp), "audit"]), reg.EXIT_AUDIT_FAIL)
        stray.unlink()

        # 2) Corrupt bytes inside <lot_id>.webp MUST fail BOTH audits
        corrupt = thumbs_dir / "1-99999999.webp"
        corrupt.write_bytes(b"not a webp at all")
        self.assertEqual(thumbs.main(["--repo-root", str(self.tmp), "audit"]), thumbs.EXIT_AUDIT_FAIL)
        self.assertEqual(reg.main(["--repo-root", str(self.tmp), "audit"]), reg.EXIT_AUDIT_FAIL)

        # 3) Valid unreferenced orphan -> warning in audit, removed cleanly by prune-orphans
        corrupt.write_bytes(TINY_WEBP_BYTES)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc_aud = thumbs.main(["--repo-root", str(self.tmp), "audit"])
        self.assertEqual(rc_aud, 0)
        aud = json.loads(buf.getvalue())
        self.assertEqual(aud["warnings_count"], 1)

        # Dry-run prune-orphans keeps file
        pr_dry = self.tmp / "prune_dry.json"
        self.assertEqual(thumbs.main(["--repo-root", str(self.tmp), "prune-orphans", "--out", str(pr_dry)]), 0)
        self.assertEqual(json.loads(pr_dry.read_text(encoding="utf-8"))["modified_files"], [])
        self.assertTrue(corrupt.is_file())

        # --write removes orphan and emits modified_files
        pr_wr = self.tmp / "prune_write.json"
        self.assertEqual(thumbs.main(["--repo-root", str(self.tmp), "prune-orphans", "--write", "--out", str(pr_wr)]), 0)
        pr_rep = json.loads(pr_wr.read_text(encoding="utf-8"))
        self.assertEqual(pr_rep["modified_files"], ["docs/thumbs/1-99999999.webp"])
        self.assertFalse(corrupt.exists())

    def test_thumbs_resolve_import_and_prune_integrate_with_git_sync(self) -> None:
        if not shutil.which("git"):
            self.skipTest("git not available")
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
            mock.patch.object(ms, "default_fetch_vinscan_html", return_value=(200, SAMPLE_IAAI_HTML)),
            mock.patch.object(ms, "probe_image_url", return_value="ok"),
        ):
            rc_res = thumbs.main([
                "--repo-root", str(self.tmp), "resolve",
                "--lots", "0-46506882", "--workers", "1", "--delay", "0",
                "--write", "--out", str(res_out),
            ])
        self.assertEqual(rc_res, 0)
        rep1 = json.loads(res_out.read_text(encoding="utf-8"))
        self._assert_resolve_report_shape(rep1)
        self.assertEqual(rep1["modified_files"], ["registry/lots/audi-q5-2021-2024/0-46506882.md"])

        buf1 = io.StringIO()
        with contextlib.redirect_stdout(buf1):
            rc_gp1 = git_sync.main(["publish", "--zone", "core", "--repo-root", str(self.tmp), "--from-report", str(res_out)])
        self.assertEqual(rc_gp1, git_sync.EXIT_OK, buf1.getvalue())
        gp1 = json.loads(buf1.getvalue())
        self.assertTrue(gp1["committed"])
        self.assertTrue(gp1["pushed"])

        # 2) `thumbs.py import-webp --write --out` -> `git_sync.py publish --from-report`
        manifest = scratch / "manifest.json"
        b64 = base64.b64encode(TINY_WEBP_BYTES).decode("ascii")
        manifest.write_text(json.dumps({"1-99999999": f"data:image/webp;base64,{b64}"}), encoding="utf-8")
        imp_out = scratch / "import_rep.json"
        self.assertEqual(
            thumbs.main([
                "--repo-root", str(self.tmp), "import-webp",
                "--manifest", str(manifest), "--write", "--out", str(imp_out),
            ]),
            0,
        )
        buf2 = io.StringIO()
        with contextlib.redirect_stdout(buf2):
            rc_gp2 = git_sync.main(["publish", "--zone", "core", "--repo-root", str(self.tmp), "--from-report", str(imp_out)])
        self.assertEqual(rc_gp2, git_sync.EXIT_OK, buf2.getvalue())

        # 3) Upgrade local_webp -> external deletes docs/thumbs/1-99999999.webp and git_sync stages the deletion!
        copart_for_999 = """<!doctype html><html><head>
        <meta name="description" content="2022 Audi Q5, VIN WA1GAAFY1R2000111: Copart ლოტი 99999999">
        <meta property="og:image" content="https://vinscan.ge/api/img/2022-audi-q5-wa1gaafy1r2000111-1.webp?src=https%3A%2F%2Fcs.copart.com%2Fv1%2Fids%2Fabc_hrs.jpg&amp;w=1200">
        </head><body>ok</body></html>"""
        upg_out = scratch / "upgrade_rep.json"
        with (
            mock.patch.object(ms, "default_fetch_vinscan_html", return_value=(200, copart_for_999)),
            mock.patch.object(ms, "probe_image_url", return_value="ok"),
        ):
            self.assertEqual(
                thumbs.main([
                    "--repo-root", str(self.tmp), "resolve",
                    "--lots", "1-99999999", "--refresh", "--workers", "1", "--delay", "0",
                    "--write", "--out", str(upg_out),
                ]),
                0,
            )
        buf3 = io.StringIO()
        with contextlib.redirect_stdout(buf3):
            rc_gp3 = git_sync.main(["publish", "--zone", "core", "--repo-root", str(self.tmp), "--from-report", str(upg_out)])
        self.assertEqual(rc_gp3, git_sync.EXIT_OK, buf3.getvalue())
        self.assertEqual(_git(self.tmp, "status", "--porcelain").stdout.strip(), "")

    def test_thumbs_soc_ast_no_git_or_write_board_and_no_proxy_reexports(self) -> None:
        src_path = REPO_ROOT / "tools" / "thumbs.py"
        source = src_path.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(src_path))

        called_names: set[str] = set()
        git_subproc_calls: list[int] = []
        top_assigns: set[str] = set()
        for node in tree.body:
            if isinstance(node, ast.Assign):
                for tgt in node.targets:
                    if isinstance(tgt, ast.Name):
                        top_assigns.add(tgt.id)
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
        for proxy_sym in ("ALLOWED_THUMB_HOSTS", "LOCAL_THUMB_RE", "validate_thumb_ref"):
            self.assertNotIn(proxy_sym, top_assigns, f"tools/thumbs.py must not proxy-reexport `{proxy_sym}`")

    def test_encode_raster_to_webp_via_encoder_if_available(self) -> None:
        if not (shutil.which("ffmpeg") or shutil.which("cwebp")):
            self.skipTest("no external WebP encoder (ffmpeg/cwebp) in PATH")
        ppm = self.tmp / "sample.ppm"
        ppm.write_bytes(b"P6\n2 2\n255\n" + bytes([255, 0, 0, 0, 255, 0, 0, 0, 255, 255, 255, 255]))
        encoded = thumbs.encode_to_webp_bytes(ppm, max_width=400, quality=78)
        self.assertTrue(reg.is_webp_bytes(encoded))


class TestThumbsReviewFixesHandoff(unittest.TestCase):
    """Regression tests reproducing handoffs/to-core/2027-01-01-thumbs-review-fixes.md items 1-4."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="auctioneer-thumbs-review-"))
        for sub in ("rules", "searches"):
            shutil.copytree(REPO_ROOT / sub, self.tmp / sub)
        for sf in (self.tmp / "searches").glob("*.yaml"):
            sf.write_text(
                re.sub(r"(?m)^status:\s+\S+", "status: active", sf.read_text(encoding="utf-8")),
                encoding="utf-8",
                newline="\n",
            )

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _seed_existing_external_iaai_lot(self) -> tuple[str, str, dict]:
        vin = "WA1EECF33N1035380"
        lid = "0-46030941"
        orig_media = {
            "thumb_url": "https://vis.iaai.com/resizer?imageKeys=46530360~SID~I1&width=400&height=300",
            "thumb_fallback_url": "https://vinscan.ge/api/img/2022-audi-q3-wa1eecf33n1035380-1.webp?src=https%3A%2F%2Fvis.iaai.com%2Fdeepzoom%3FimageKey%3D46530360~SID~I1&w=400",
            "source": "vinscan",
            "resolved_at": "2026-12-26T20:38:09Z",
        }
        _seed_vehicle_and_lot(self.tmp, vin=vin, lot_id=lid, line="audi-q3-2021-2024", media=orig_media)
        return vin, lid, orig_media

    def test_review_fix_1_refresh_preserves_external_on_transient_errors_and_replaces_on_real_404(self) -> None:
        vin, lid, orig_media = self._seed_existing_external_iaai_lot()
        vs_html = (
            '<!doctype html><html><head>'
            f'<meta name="description" content="2022 Audi Q3, VIN {vin}: IAAI ლოტი 46030941">'
            f'<meta property="og:image" content="https://vinscan.ge/api/img/2022-audi-q3-{vin.lower()}-1.webp?src=https%3A%2F%2Fvis.iaai.com%2Fdeepzoom%3FimageKey%3D46530360~SID~I1&amp;w=1200">'
            '</head><body>ok</body></html>'
        )
        br_archive_html = (
            '<!doctype html><html><head>'
            f'<meta property="og:image" content="https://i1.carstat.dev/iaai/audi/q3/2022/46030941/{vin}-1-abc.webp">'
            '</head><body></body></html>'
        )

        # 1a) VinScan TimeoutError + Bid Rider archive-only -> card MUST NOT change!
        rep_a = thumbs.resolve_registry_thumbs(
            self.tmp,
            lot_ids=[lid],
            refresh=True,
            verify=True,
            workers=1,
            delay=0.0,
            write=True,
            fetcher=lambda _v: (_ for _ in ()).throw(TimeoutError("vinscan timeout")),
            bid_rider_fetcher=lambda _v: (200, br_archive_html),
            bytes_fetcher=lambda _u: TINY_WEBP_BYTES,
        )
        self.assertEqual(rep_a["modified_files"], [])
        self.assertEqual(rep_a["status"], "transient_error")
        self.assertTrue(rep_a["missing"][0].get("preserved_existing"))
        self.assertEqual(reg.load_all_lots(self.tmp)[lid]["media"], orig_media)
        self.assertFalse((self.tmp / "docs" / "thumbs" / f"{lid}.webp").exists())

        # 1b) VinScan 200, bool verifier returns False for both + Bid Rider archive-only -> card MUST NOT change!
        rep_b = thumbs.resolve_registry_thumbs(
            self.tmp,
            lot_ids=[lid],
            refresh=True,
            verify=True,
            workers=1,
            delay=0.0,
            write=True,
            fetcher=lambda _v: (200, vs_html),
            bid_rider_fetcher=lambda _v: (200, br_archive_html),
            verifier=lambda _u: False,
            bytes_fetcher=lambda _u: TINY_WEBP_BYTES,
        )
        self.assertEqual(rep_b["modified_files"], [])
        self.assertEqual(rep_b["status"], "transient_error")
        self.assertTrue(rep_b["missing"][0].get("preserved_existing"))
        self.assertEqual(reg.load_all_lots(self.tmp)[lid]["media"], orig_media)

        # 1c) VinScan 200, bool verifier returns False ONLY for vis.iaai.com, Bid Rider 404 -> card MUST NOT change!
        rep_c = thumbs.resolve_registry_thumbs(
            self.tmp,
            lot_ids=[lid],
            refresh=True,
            verify=True,
            workers=1,
            delay=0.0,
            write=True,
            fetcher=lambda _v: (200, vs_html),
            bid_rider_fetcher=lambda _v: (404, ""),
            verifier=lambda u: not u.startswith("https://vis.iaai.com/"),
        )
        self.assertEqual(rep_c["modified_files"], [])
        self.assertEqual(rep_c["status"], "transient_error")
        self.assertTrue(rep_c["missing"][0].get("preserved_existing"))
        self.assertEqual(reg.load_all_lots(self.tmp)[lid]["media"], orig_media)

        # 1d) Real HTTP 404 on BOTH external images -> replacement with Bid Rider archive WebP MUST happen!
        err404_opener = mock.MagicMock()
        err404_opener.open.side_effect = urllib.error.HTTPError("https://vis.iaai.com/resizer?x=1", 404, "Not Found", {}, None)
        with mock.patch.object(ms, "_build_safe_opener", return_value=err404_opener):
            rep_404 = thumbs.resolve_registry_thumbs(
                self.tmp,
                lot_ids=[lid],
                refresh=True,
                verify=True,
                workers=1,
                delay=0.0,
                write=True,
                fetcher=lambda _v: (200, vs_html),
                bid_rider_fetcher=lambda _v: (200, br_archive_html),
                bytes_fetcher=lambda _u: TINY_WEBP_BYTES,
            )
        self.assertEqual(rep_404["status"], "ok")
        self.assertEqual(rep_404["fallback_local_count"], 1)
        self.assertEqual(reg.load_all_lots(self.tmp)[lid]["media"]["source"], "local_webp")
        self.assertEqual(reg.load_all_lots(self.tmp)[lid]["media"]["thumb_url"], f"thumbs/{lid}.webp")
        self.assertTrue((self.tmp / "docs" / "thumbs" / f"{lid}.webp").is_file())

    def test_review_fix_2_circuit_breaker_recovers_after_three_skeletons_in_13_lot_batch(self) -> None:
        # 13 lots, workers=1: first 3 return VinScan skeleton, remaining 10 return valid HTML; Bid Rider 404 -> resolved_count == 10!
        vins_and_lids: list[tuple[str, str]] = []
        for idx in range(13):
            vin = f"WA1AAAFY{idx % 10}R2000{idx:03d}"
            lid = f"0-51000{idx:03d}"
            vins_and_lids.append((vin, lid))
            _seed_vehicle_and_lot(self.tmp, vin=vin, lot_id=lid)

        skeleton_vins = {v for v, _ in vins_and_lids[:3]}
        lid_by_vin = dict(vins_and_lids)

        def fake_vs(vin: str) -> tuple[int, str]:
            if vin in skeleton_vins:
                return 200, SAMPLE_SKELETON_HTML
            raw_num = lid_by_vin[vin].split("-", 1)[1]
            html_ok = (
                '<!doctype html><html><head>'
                f'<meta name="description" content="2022 Audi Q5, VIN {vin}: IAAI ლოტი {raw_num}">'
                f'<meta property="og:image" content="https://vinscan.ge/api/img/2022-audi-q5-{vin.lower()}-1.webp?src=https%3A%2F%2Fvis.iaai.com%2Fdeepzoom%3FimageKey%3D{raw_num}~I1&amp;w=1200">'
                '</head><body>ok</body></html>'
            )
            return 200, html_ok

        rep = thumbs.resolve_registry_thumbs(
            self.tmp,
            workers=1,
            delay=0.0,
            circuit_cooldown=0.02,
            verify=True,
            write=True,
            fetcher=fake_vs,
            bid_rider_fetcher=lambda _v: (404, ""),
            verifier=lambda _u: True,
        )
        self.assertEqual(rep["status"], "ok")
        self.assertEqual(rep["selected_count"], 13)
        self.assertEqual(rep["resolved_count"], 10)
        self.assertEqual(rep["missing_count"], 3)
        self.assertEqual({m["lot_id"] for m in rep["missing"]}, {lid for _, lid in vins_and_lids[:3]})

    def test_review_fix_3_total_transient_failure_returns_exit_code_2_while_partial_returns_0(self) -> None:
        vin, lid, orig_media = self._seed_existing_external_iaai_lot()
        _seed_vehicle_and_lot(self.tmp, vin="WA1EAAFY8N2064749", lot_id="0-46506882")

        # 1) Total transient failure (offline) -> EXIT_TRANSIENT_FAIL (2), status == "transient_error"
        out_fail = self.tmp / "fail_rep.json"
        with (
            mock.patch.object(ms, "default_fetch_vinscan_html", side_effect=OSError("network unreachable")),
            mock.patch.object(ms, "default_fetch_bid_rider_html", side_effect=OSError("network unreachable")),
        ):
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc_fail = thumbs.main([
                    "--repo-root", str(self.tmp), "resolve",
                    "--lots", lid, "--refresh", "--workers", "1", "--delay", "0",
                    "--write", "--out", str(out_fail),
                ])
        self.assertEqual(rc_fail, thumbs.EXIT_TRANSIENT_FAIL)
        rep_fail = json.loads(out_fail.read_text(encoding="utf-8"))
        self.assertEqual(rep_fail["status"], "transient_error")
        self.assertEqual(rep_fail["resolved_count"], 0)
        self.assertEqual(rep_fail["missing_count"], 1)
        self.assertEqual(rep_fail["modified_files"], [])
        self.assertEqual(reg.load_all_lots(self.tmp)[lid]["media"], orig_media)

        # 2) Partial success (1 resolved, 1 network error) -> EXIT_OK (0), status == "ok"
        def partial_vs(v: str, **_kw: object) -> tuple[int, str]:
            if v == "WA1EAAFY8N2064749":
                return 200, SAMPLE_IAAI_HTML
            raise OSError("network unreachable")

        out_part = self.tmp / "partial_rep.json"
        with (
            mock.patch.object(ms, "default_fetch_vinscan_html", side_effect=partial_vs),
            mock.patch.object(ms, "default_fetch_bid_rider_html", side_effect=OSError("network unreachable")),
            mock.patch.object(ms, "probe_image_url", return_value="ok"),
        ):
            buf2 = io.StringIO()
            with contextlib.redirect_stdout(buf2):
                rc_part = thumbs.main([
                    "--repo-root", str(self.tmp), "resolve",
                    "--lots", f"{lid},0-46506882", "--refresh", "--workers", "1", "--delay", "0",
                    "--write", "--out", str(out_part),
                ])
        self.assertEqual(rc_part, thumbs.EXIT_OK)
        rep_part = json.loads(out_part.read_text(encoding="utf-8"))
        self.assertEqual(rep_part["status"], "ok")
        self.assertEqual(rep_part["resolved_count"], 1)
        self.assertEqual(rep_part["missing_count"], 1)

    def test_review_fix_4_width_limit_400px_in_cli_and_audits_and_unused_helpers_removed(self) -> None:
        _seed_vehicle_and_lot(self.tmp, vin="WA1GAAFY1R2000111", lot_id="1-99999999")
        wide_webp = _make_synthetic_vp8x_webp(1600, 1200)
        wide_file = self.tmp / "wide.webp"
        wide_file.write_bytes(wide_webp)

        # 1) import-webp rejects --max-width 1600 (> 400)
        rc_maxw = thumbs.main([
            "--repo-root", str(self.tmp), "import-webp",
            "--lot", "1-99999999", "--image", str(wide_file), "--max-width", "1600", "--write",
        ])
        self.assertEqual(rc_maxw, thumbs.EXIT_ERROR)
        self.assertFalse((self.tmp / "docs" / "thumbs" / "1-99999999.webp").exists())

        # 2) Placing a 1600x1200 WebP directly in docs/thumbs/ fails BOTH thumbs.py audit and registry.py audit!
        thumbs_dir = self.tmp / "docs" / "thumbs"
        thumbs_dir.mkdir(parents=True, exist_ok=True)
        (thumbs_dir / "1-99999999.webp").write_bytes(wide_webp)

        buf_t = io.StringIO()
        with contextlib.redirect_stdout(buf_t):
            rc_ta = thumbs.main(["--repo-root", str(self.tmp), "audit"])
        self.assertEqual(rc_ta, thumbs.EXIT_AUDIT_FAIL)
        self.assertIn("1600px exceeds 400px", buf_t.getvalue())

        buf_r = io.StringIO()
        with contextlib.redirect_stdout(buf_r):
            rc_ra = reg.main(["--repo-root", str(self.tmp), "audit"])
        self.assertEqual(rc_ra, reg.EXIT_AUDIT_FAIL)
        self.assertIn("1600px exceeds 400px", buf_r.getvalue())

        # 3) Unused helpers are removed from tools/thumbs.py
        for removed in ("convert_to_webp", "save_local_webp_from_bytes", "save_local_webp_fallback"):
            self.assertFalse(hasattr(thumbs, removed), f"Unused helper `thumbs.{removed}` should be removed")

    def test_refresh_external_link_handoff_item_1_http_status_classification_and_403_preserve(self) -> None:
        # 1) Direct probe_image_url classification: 400/401/403/500/520/522/530 -> transient_error; 404/410 -> missing
        test_url = "https://vis.iaai.com/resizer?imageKeys=46530360~SID~I1&width=400&height=300"
        for code in (400, 401, 403, 500, 520, 522, 530):
            opener = mock.MagicMock()
            opener.open.side_effect = urllib.error.HTTPError(test_url, code, f"HTTP {code}", {}, None)
            with mock.patch.object(ms, "_build_safe_opener", return_value=opener):
                self.assertEqual(ms.probe_image_url(test_url), "transient_error", f"HTTP {code}")

        for code in (404, 410):
            opener = mock.MagicMock()
            opener.open.side_effect = urllib.error.HTTPError(test_url, code, f"HTTP {code}", {}, None)
            with mock.patch.object(ms, "_build_safe_opener", return_value=opener):
                self.assertEqual(ms.probe_image_url(test_url), "missing", f"HTTP {code}")

        # 2) Scenario 1: refresh=True, VinScan 200, probe gets 403 on both images, Bid Rider returns carstat archive -> preserved!
        vin, lid, orig_media = self._seed_existing_external_iaai_lot()
        vs_html = (
            '<!doctype html><html><head>'
            f'<meta name="description" content="2022 Audi Q3, VIN {vin}: IAAI ლოტი 46030941">'
            f'<meta property="og:image" content="https://vinscan.ge/api/img/2022-audi-q3-{vin.lower()}-1.webp?src=https%3A%2F%2Fvis.iaai.com%2Fdeepzoom%3FimageKey%3D46530360~SID~I1&amp;w=1200">'
            '</head><body>ok</body></html>'
        )
        br_archive_html = (
            '<!doctype html><html><head>'
            f'<meta property="og:image" content="https://i1.carstat.dev/iaai/audi/q3/2022/46030941/{vin}-1-abc.webp">'
            '</head><body></body></html>'
        )

        err403_opener = mock.MagicMock()
        err403_opener.open.side_effect = urllib.error.HTTPError(test_url, 403, "Forbidden", {}, None)
        with mock.patch.object(ms, "_build_safe_opener", return_value=err403_opener):
            rep_403 = thumbs.resolve_registry_thumbs(
                self.tmp,
                lot_ids=[lid],
                refresh=True,
                verify=True,
                workers=1,
                delay=0.0,
                write=True,
                fetcher=lambda _v: (200, vs_html),
                bid_rider_fetcher=lambda _v: (200, br_archive_html),
                bytes_fetcher=lambda _u: TINY_WEBP_BYTES,
            )
        self.assertEqual(rep_403["status"], "transient_error")
        self.assertEqual(rep_403["modified_files"], [])
        self.assertTrue(rep_403["missing"][0].get("preserved_existing"))
        self.assertEqual(reg.load_all_lots(self.tmp)[lid]["media"], orig_media)
        self.assertFalse((self.tmp / "docs" / "thumbs" / f"{lid}.webp").exists())

        # 3) Control: HTTP 404 on both images still replaces with Bid Rider archive WebP
        err404_opener = mock.MagicMock()
        err404_opener.open.side_effect = urllib.error.HTTPError(test_url, 404, "Not Found", {}, None)
        with mock.patch.object(ms, "_build_safe_opener", return_value=err404_opener):
            rep_404 = thumbs.resolve_registry_thumbs(
                self.tmp,
                lot_ids=[lid],
                refresh=True,
                verify=True,
                workers=1,
                delay=0.0,
                write=True,
                fetcher=lambda _v: (200, vs_html),
                bid_rider_fetcher=lambda _v: (200, br_archive_html),
                bytes_fetcher=lambda _u: TINY_WEBP_BYTES,
            )
        self.assertEqual(rep_404["status"], "ok")
        self.assertEqual(rep_404["fallback_local_count"], 1)
        self.assertEqual(reg.load_all_lots(self.tmp)[lid]["media"]["source"], "local_webp")

    def test_refresh_external_link_handoff_item_2_timeout_never_replaces_vinscan_with_bid_rider(self) -> None:
        vin_ext = "WA1E2AFY3M2125209"
        lid_ext = "1-65464556"
        orig_media = {
            "thumb_url": "https://cs.copart.com/v1/AUTH_svc.pdoc00001/ids-c-prod-lpp/1126/orig_ful.jpg",
            "thumb_fallback_url": f"https://vinscan.ge/api/img/2021-audi-q5-{vin_ext.lower()}-1.webp?src=https%3A%2F%2Fcs.copart.com%2Fv1%2Forig_hrs.jpg&w=400",
            "source": "vinscan",
            "resolved_at": "2026-12-26T20:38:09Z",
        }
        _seed_vehicle_and_lot(self.tmp, vin=vin_ext, lot_id=lid_ext, media=orig_media)

        vin_new = "3VV4B7AX2MM155900"
        lid_new = "1-75455756"
        _seed_vehicle_and_lot(self.tmp, vin=vin_new, lot_id=lid_new, media=None)

        br_ext_html = (
            f'<html><body><h1>{vin_ext} Copart 65464556</h1>'
            '<img src="https://cs.copart.com/v1/AUTH_svc.pdoc00001/ids-c-prod-lpp/1126/other_hrs.jpg">'
            '</body></html>'
        )

        # 1) Existing external vinscan lot on --refresh with VinScan TimeoutError + Bid Rider cs.copart.com -> preserved!
        rep_ext = thumbs.resolve_registry_thumbs(
            self.tmp,
            lot_ids=[lid_ext],
            refresh=True,
            verify=True,
            workers=1,
            delay=0.0,
            write=True,
            fetcher=lambda _v: (_ for _ in ()).throw(TimeoutError("vinscan timeout")),
            bid_rider_fetcher=lambda _v: (200, br_ext_html),
            verifier=lambda _u: True,
        )
        self.assertEqual(rep_ext["status"], "transient_error")
        self.assertEqual(rep_ext["modified_files"], [])
        self.assertTrue(rep_ext["missing"][0].get("preserved_existing"))
        self.assertEqual(reg.load_all_lots(self.tmp)[lid_ext]["media"], orig_media)

        # 2) Lot WITHOUT existing photo under the exact same TimeoutError + Bid Rider -> receives bid_rider link!
        rep_new = thumbs.resolve_registry_thumbs(
            self.tmp,
            lot_ids=[lid_new],
            refresh=False,
            verify=True,
            workers=1,
            delay=0.0,
            write=True,
            fetcher=lambda _v: (_ for _ in ()).throw(TimeoutError("vinscan timeout")),
            bid_rider_fetcher=lambda _v: (200, SAMPLE_BID_RIDER_HTML),
            verifier=lambda _u: True,
        )
        self.assertEqual(rep_new["status"], "ok")
        self.assertEqual(rep_new["resolved_count"], 1)
        lot_new_media = reg.load_all_lots(self.tmp)[lid_new]["media"]
        self.assertEqual(lot_new_media["source"], "bid_rider")
        self.assertTrue(lot_new_media["thumb_url"].endswith("_ful.jpg"))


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
        res = ms.parse_vinscan_gallery_html(
            html_doc,
            expected_vin="3VV2B7AX9MM026947",
            expected_lot_id="1-79184546",
        )
        self.assertEqual(res["status"], "ok")
        self.assertEqual([p["index"] for p in res["photos"]], [1, 2, 13])
        self.assertEqual(res["photos"][0]["urls"][0], "https://cs.copart.com/v1/ids/1226/aaa_hrs.jpg")
        self.assertEqual(res["photos"][0]["urls"][1], "https://cs.copart.com/v1/ids/1226/aaa_ful.jpg")
        self.assertIn("w=1200", res["photos"][0]["urls"][2])
        self.assertEqual(res["photos"][2]["urls"][0], "https://cs.copart.com/v1/ids/1226/sticker_vhrs.jpg")

    def test_parse_vinscan_gallery_iaai_derives_highres_and_rejects_relist_mismatch(self) -> None:
        html_doc = """<!doctype html><html><head>
        <meta name="description" content="2021 VW Tiguan, VIN 3VV2B7AX8MM084760: IAAI ლოტი 46698917">
        </head><body>
        <img src="/api/img/2021-vw-tiguan-3vv2b7ax8mm084760-1.webp?src=https%3A%2F%2Fvis.iaai.com%2Fdeepzoom%3FimageKey%3D47199498~I1&amp;w=264">
        <img src="/api/img/2021-vw-tiguan-3vv2b7ax8mm084760-14.webp?src=https%3A%2F%2Fvis.iaai.com%2Fdeepzoom%3FimageKey%3D47199498~I116&amp;w=264">
        </body></html>"""
        ok = ms.parse_vinscan_gallery_html(
            html_doc,
            expected_vin="3VV2B7AX8MM084760",
            expected_lot_id="0-46698917",
        )
        self.assertEqual(ok["status"], "ok")
        self.assertEqual(len(ok["photos"]), 2)
        self.assertIn("width=1600", ok["photos"][1]["urls"][0])
        self.assertIn("47199498~I116", ok["photos"][1]["urls"][0])

        mismatch = ms.parse_vinscan_gallery_html(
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
        ok = ms.parse_bid_rider_gallery_html(
            html_doc,
            expected_vin="3VV2B7AX8MM084760",
            expected_lot_id="0-46698917",
        )
        self.assertEqual(ok["status"], "ok")
        self.assertEqual([p["index"] for p in ok["photos"]], [1, 2, 3])

        mismatch = ms.parse_bid_rider_gallery_html(
            html_doc,
            expected_vin="3VV2B7AX8MM084760",
            expected_lot_id="0-11111111",
        )
        self.assertEqual(mismatch["status"], "lot_mismatch")

    def test_detect_image_ext(self) -> None:
        self.assertEqual(ms.detect_image_ext(b"\xff\xd8\xff\xe0" + b"\x00" * 16), ".jpg")
        self.assertEqual(ms.detect_image_ext(b"\x89PNG\r\n\x1a\n" + b"\x00" * 16), ".png")
        self.assertEqual(ms.detect_image_ext(TINY_WEBP_BYTES), ".webp")
        self.assertIsNone(ms.detect_image_ext(b"<!doctype html><html>error</html>"))


if __name__ == "__main__":
    unittest.main()
