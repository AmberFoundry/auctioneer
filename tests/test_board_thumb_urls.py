#!/usr/bin/env python3
"""Форматы ссылок на фото: что строит `core` и что ожидает сайт (`docs/common.js`).

Отдельный файл, а не `test_board_contract.py`: тот останавливает публикацию сайта,
а смена формата ссылки только лишает сайт уменьшенных фото. Этот тест выполняется в CI.
"""

from __future__ import annotations

import re
import sys
import unittest
import urllib.parse
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "tools"))

import media_sources as ms  # noqa: E402

VIN = "WA1EECF33N1035380"


def _js_regex(source: str, marker: str) -> re.Pattern[str]:
    """Достаёт из `thumbCandidates` регулярное выражение вида `/.../i.test(primary)`."""
    for body in re.findall(r"/(\^https(?:\\.|[^/\r\n])+)/i\.test\(primary\)", source):
        if marker in body:
            return re.compile(body.replace("\\/", "/"), re.I)
    raise AssertionError(f"docs/common.js: не найден шаблон ссылки для `{marker}`")


def _vinscan_page(auction: str, lot: str, src: str) -> str:
    proxy = f"https://vinscan.ge/api/img/{VIN.lower()}-1.webp?src={urllib.parse.quote(src, safe='')}&amp;w=800"
    return (
        f'<meta name="description" content="{VIN} {auction} lot {lot}">'
        f'<meta property="og:image" content="{proxy}">'
    )


class TestThumbUrlFormats(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.js = (REPO_ROOT / "docs" / "common.js").read_text(encoding="utf-8")
        cls.copart = _js_regex(cls.js, "copart")
        cls.iaai = _js_regex(cls.js, "iaai")

    def _assert_iaai(self, url: str) -> None:
        self.assertRegex(url, self.iaai)
        query = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
        self.assertTrue({"width", "height"} <= set(query), url)

    def _assert_vinscan(self, url: str) -> None:
        # те же условия, что в vinscanWidth()
        self.assertIn("p.hostname.toLowerCase() === 'vinscan.ge' && p.pathname.startsWith('/api/img/')", self.js)
        self.assertIn("p.searchParams.set('w', String(w))", self.js)
        parsed = urllib.parse.urlparse(url)
        self.assertEqual(parsed.hostname, "vinscan.ge")
        self.assertTrue(parsed.path.startswith("/api/img/"), url)
        self.assertIn("w", urllib.parse.parse_qs(parsed.query))

    def test_vinscan_links(self) -> None:
        for variant in ("vhrs", "hrs", "ful", "thb"):
            src = f"https://cs.copart.com/v1/AUTH/lpp/0126/abc_{variant}.jpg"
            res = ms.parse_vinscan_html(_vinscan_page("Copart", "78334576", src), expected_vin=VIN, expected_lot_id="1-78334576")
            self.assertEqual(res["status"], "ok", variant)
            self.assertRegex(res["thumb_url"], self.copart)
            self._assert_vinscan(res["thumb_fallback_url"])

        src = "https://vis.iaai.com/resizer?imageKeys=46030941~SID~I1&width=845&height=633"
        res = ms.parse_vinscan_html(_vinscan_page("IAAI", "46030941", src), expected_vin=VIN, expected_lot_id="0-46030941")
        self.assertEqual(res["status"], "ok")
        self._assert_iaai(res["thumb_url"])
        self._assert_vinscan(res["thumb_fallback_url"])

    def test_bid_rider_links(self) -> None:
        page = f'<h1>{VIN} Copart 78334576</h1><img src="https://cs.copart.com/v1/AUTH/lpp/0126/abc_hrs.jpg">'
        res = ms.parse_bid_rider_html(page, expected_vin=VIN, expected_lot_id="1-78334576")
        self.assertRegex(res["thumb_url"], self.copart)

        page = f'<h1>{VIN} IAAI 46030941</h1><img src="https://vis.iaai.com/resizer?imageKeys=46030941~SID~I1">'
        res = ms.parse_bid_rider_html(page, expected_vin=VIN, expected_lot_id="0-46030941")
        self._assert_iaai(res["thumb_url"])


if __name__ == "__main__":
    unittest.main()
