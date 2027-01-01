#!/usr/bin/env python3
"""Shared read-only SSR media source parsers & hardened HTTPS helpers (VinScan.ge / Bid Rider).

Used by both `tools/thumbs.py` (thumbnails) and `tools/triage.py` (high-res photo galleries)
without introducing any `triage -> thumbs` dependency or `subprocess` import.

Dependencies: Python stdlib + `tools/registry.py` (read-only constants/validators only).
"""

from __future__ import annotations

import html
import re
import struct
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import registry as reg  # noqa: E402

VINSCAN_BASE_URL = "https://vinscan.ge"
BID_RIDER_BASE_URL = "https://bid-rider.com"
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)
DEFAULT_TIMEOUT_SEC = 15.0
MAX_HTML_BYTES = 2_000_000
MAX_IMAGE_DOWNLOAD_BYTES = 10_000_000
DEFAULT_CIRCUIT_THRESHOLD = 3
DEFAULT_CIRCUIT_COOLDOWN_SEC = 2.0
DEFAULT_CIRCUIT_MAX_REOPENS = 2

_DEFINITIVE_MISSING_HTTP_CODES = frozenset({404, 410})

VINSCAN_ALLOWED_HOSTS = frozenset({"vinscan.ge", "www.vinscan.ge"})
BID_RIDER_ALLOWED_HOSTS = frozenset({"bid-rider.com", "www.bid-rider.com"})

_META_TAG_RE = re.compile(r"<meta\b[^>]*>", re.I)
_ATTR_RE = re.compile(r'([a-zA-Z0-9_:-]+)\s*=\s*(?:"([^"]*)"|\'([^\']*)\')')
_DESC_LOT_RE = re.compile(
    r"\b(IAAI|Copart)\s+(?:ლოტი|lot|#|№|·|•)?\s*([0-9]{6,10})\b",
    re.I,
)
_GENERIC_SKELETON_RE = re.compile(r"უფასო VIN შემოწმება:\s*Copart და IAAI", re.I)
_COPART_IMG_RE = re.compile(
    r"^(https://cs\.copart\.com/.+?)_(vhrs|hrs|ful|thb)\.jpg(\?.*)?$",
    re.I,
)
_COPART_ANY_IMG_RE = re.compile(
    r"https://cs\.copart\.com/[^\"'\s<>]+_(?:vhrs|hrs|ful|thb)\.jpg(?:\?[^\"'\s<>]*)?",
    re.I,
)
_IAAI_ANY_IMG_RE = re.compile(r"https://vis\.iaai\.com/[^\"'\s<>]+", re.I)
_CARSTAT_IMG_RE = re.compile(
    r"https://[a-z0-9.-]*carstat\.dev/(copart|iaai)/[^\"'\s<>]+?/([0-9]{6,10})/([A-HJ-NPR-Z0-9]{17})-(\d+)[^\"'\s<>]*\.(?:webp|jpg|jpeg)",
    re.I,
)
_API_IMG_RE = re.compile(r'(?:https://vinscan\.ge)?(/api/img/[^"\'\s<>]+)', re.I)
_VINSCAN_INDEX_RE = re.compile(r"-(\d+)\.(?:webp|jpg|jpeg|png)$", re.I)
_SIMILAR_SECTION_RE = re.compile(
    r"(?:similar[-_\s]+(?:vehicles|lots|cars)|related[-_\s]+(?:vehicles|lots|cars)|"
    r"похожие\s+(?:авто|лоты)|схожі\s+(?:авто|лоти)|მსგავსი\s+ავტომობილ)",
    re.I,
)

HtmlFetcherFn = Callable[[str], tuple[int, str]]
UrlVerifierFn = Callable[[str], bool | str]
BytesFetcherFn = Callable[[str], bytes]


# ---------------------------------------------------------------------------
# Binary image inspection (pure stdlib)
# ---------------------------------------------------------------------------

def detect_image_ext(data: bytes) -> str | None:
    """Detect raster image file extension from magic bytes, rejecting HTML/error payloads."""
    if not data or len(data) < 12:
        return None
    if data[:3] == b"\xff\xd8\xff":
        return ".jpg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return ".png"
    if reg.is_webp_bytes(data):
        return ".webp"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return ".gif"
    return None


def read_image_dimensions(data: bytes) -> tuple[int, int] | None:
    """Return `(width, height)` for WebP, PNG, GIF, or JPEG payloads (pure stdlib)."""
    ext = detect_image_ext(data)
    if ext == ".webp":
        return reg.read_webp_dimensions(data)
    if ext == ".png" and len(data) >= 24:
        w, h = struct.unpack(">II", data[16:24])
        return (w, h) if w > 0 and h > 0 else None
    if ext == ".gif" and len(data) >= 10:
        w, h = struct.unpack("<HH", data[6:10])
        return (w, h) if w > 0 and h > 0 else None
    if ext == ".jpg":
        idx = 2
        n = len(data)
        while idx + 4 <= n:
            if data[idx] != 0xFF:
                break
            while idx < n and data[idx] == 0xFF:
                idx += 1
            if idx >= n:
                break
            marker = data[idx]
            idx += 1
            if marker in (0xD8, 0xD9, 0x01) or (0xD0 <= marker <= 0xD7):
                continue
            if idx + 2 > n:
                break
            seg_len = struct.unpack(">H", data[idx:idx + 2])[0]
            if seg_len < 2 or idx + seg_len > n:
                break
            if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
                if seg_len >= 7:
                    h, w = struct.unpack(">HH", data[idx + 3:idx + 7])
                    return (w, h) if w > 0 and h > 0 else None
                break
            idx += seg_len
    return None


# ---------------------------------------------------------------------------
# URL allowlists & SSR HTML parsing helpers
# ---------------------------------------------------------------------------

def is_allowed_thumb_url(url: str) -> bool:
    """Return True iff `url` is a valid https:// URL on `registry.ALLOWED_THUMB_HOSTS`."""
    return isinstance(url, str) and url.startswith("https://") and reg.validate_thumb_ref(url) is None


def is_allowed_download_url(url: str) -> bool:
    """Return True iff `url` is an allowed https:// photo download URL (CDN allowlist or carstat.dev)."""
    if not isinstance(url, str) or not url.startswith("https://"):
        return False
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in url):
        return False
    parsed = urllib.parse.urlparse(url)
    host = (parsed.hostname or "").lower()
    if not parsed.path or parsed.path == "/":
        return False
    if host in reg.ALLOWED_THUMB_HOSTS:
        return True
    return host == "carstat.dev" or host.endswith(".carstat.dev")


def _extract_meta_content(html_text: str, *, attr_name: str, attr_value: str) -> str | None:
    target = attr_value.lower()
    for tag in _META_TAG_RE.findall(html_text):
        attrs: dict[str, str] = {}
        for m in _ATTR_RE.finditer(tag):
            attrs[m.group(1).lower()] = html.unescape(m.group(2) if m.group(2) is not None else (m.group(3) or ""))
        if attrs.get(attr_name.lower(), "").lower() == target and attrs.get("content"):
            return attrs["content"].strip()
    return None


def _extract_iaai_image_key(url: str) -> str | None:
    parsed = urllib.parse.urlparse(url)
    if (parsed.hostname or "").lower() != "vis.iaai.com":
        return None
    for key, val in urllib.parse.parse_qsl(parsed.query, keep_blank_values=False):
        if key.lower() in ("imagekey", "imagekeys") and val.strip():
            return val.strip()
    return None


def _contains_lot_number(html_text: str, raw_num: str, *, platform_prefix: str | None = None) -> bool:
    """Confirm `raw_num` appears as a whole digit token (and does not conflict with platform)."""
    if not raw_num or not re.search(rf"(?<!\d){re.escape(raw_num)}(?!\d)", html_text):
        return False
    if platform_prefix in ("0", "1"):
        has_iaai = bool(re.search(r"\bIAAI\b", html_text, re.I))
        has_copart = bool(re.search(r"\bCopart\b", html_text, re.I))
        if platform_prefix == "0" and has_copart and not has_iaai:
            return False
        if platform_prefix == "1" and has_iaai and not has_copart:
            return False
    return True


def _normalize_vinscan_proxy_url(raw_url: str, width: int = 400) -> str | None:
    url = html.unescape(raw_url).strip()
    if url.startswith("/"):
        url = f"{VINSCAN_BASE_URL}{url}"
    parsed = urllib.parse.urlparse(url)
    if (parsed.hostname or "").lower() != "vinscan.ge" or not parsed.path.startswith("/api/img/"):
        return None
    qs = urllib.parse.parse_qs(parsed.query, keep_blank_values=False)
    src_vals = qs.get("src")
    if not src_vals or not src_vals[0].strip():
        return None
    new_query = urllib.parse.urlencode({"src": src_vals[0].strip(), "w": str(int(width))})
    candidate = urllib.parse.urlunparse(("https", "vinscan.ge", parsed.path, "", new_query, ""))
    return candidate if is_allowed_thumb_url(candidate) else None


def _derive_upstream_thumb_url(vinscan_proxy_url: str, *, iaai_width: int = 400, iaai_height: int = 300) -> str | None:
    parsed = urllib.parse.urlparse(vinscan_proxy_url)
    qs = urllib.parse.parse_qs(parsed.query, keep_blank_values=False)
    src_list = qs.get("src")
    if not src_list:
        return None
    src = src_list[0].strip()
    sp = urllib.parse.urlparse(src)
    host = (sp.hostname or "").lower()

    if host == "vis.iaai.com":
        img_key = _extract_iaai_image_key(src)
        if img_key:
            q = urllib.parse.urlencode({
                "imageKeys": img_key,
                "width": str(int(iaai_width)),
                "height": str(int(iaai_height)),
            })
            cand = f"https://vis.iaai.com/resizer?{q}"
            return cand if is_allowed_thumb_url(cand) else None
        return None

    if host == "cs.copart.com":
        m = _COPART_IMG_RE.match(src)
        if m:
            # Canonical `_ful.jpg` (960x720, sharp on lot.html); board table derives `_thb.jpg`
            suffix = m.group(3) or ""
            cand = f"{m.group(1)}_ful.jpg{suffix}"
            return cand if is_allowed_thumb_url(cand) else None
        return src if is_allowed_thumb_url(src) else None

    return None


def _derive_upstream_gallery_urls(
    vinscan_proxy_url: str,
    *,
    iaai_width: int = 1600,
    iaai_height: int = 1200,
) -> list[str]:
    """Derive ordered high-resolution upstream photo URLs from a VinScan /api/img proxy URL."""
    parsed = urllib.parse.urlparse(vinscan_proxy_url)
    qs = urllib.parse.parse_qs(parsed.query, keep_blank_values=False)
    src_list = qs.get("src")
    if not src_list:
        return []
    src = src_list[0].strip()
    sp = urllib.parse.urlparse(src)
    host = (sp.hostname or "").lower()

    if host == "vis.iaai.com":
        img_key = _extract_iaai_image_key(src)
        if img_key:
            q = urllib.parse.urlencode({
                "imageKeys": img_key,
                "width": str(int(iaai_width)),
                "height": str(int(iaai_height)),
            })
            cand = f"https://vis.iaai.com/resizer?{q}"
            return [cand] if is_allowed_thumb_url(cand) else []
        return []

    if host == "cs.copart.com":
        m = _COPART_IMG_RE.match(src)
        if m:
            prefix, variant, suffix = m.group(1), m.group(2).lower(), m.group(3) or ""
            cands = (
                [f"{prefix}_vhrs.jpg{suffix}"]
                if variant == "vhrs"
                else [f"{prefix}_hrs.jpg{suffix}", f"{prefix}_ful.jpg{suffix}"]
            )
            return [c for c in cands if is_allowed_thumb_url(c)]
        return [src] if is_allowed_thumb_url(src) else []

    return []


def _extract_page_lot_id(html_text: str, description: str | None) -> str | None:
    for text in (description or "", html_text[:60000]):
        m = _DESC_LOT_RE.search(text)
        if m:
            auction = m.group(1).upper()
            raw_num = m.group(2)
            prefix = "0" if auction == "IAAI" else "1"
            return f"{prefix}-{raw_num}"
    return None


def _scope_bid_rider_main_html(html_text: str, expected_vin: str | None) -> str:
    """Trim trailing 'Similar/Related vehicles' sections and foreign-VIN blocks from Bid Rider HTML."""
    cutoff = len(html_text)
    m_sim = _SIMILAR_SECTION_RE.search(html_text)
    if m_sim:
        cutoff = min(cutoff, m_sim.start())
    if expected_vin:
        vin_u = expected_vin.strip().upper()
        for m in _CARSTAT_IMG_RE.finditer(html_text):
            if m.group(3).upper() != vin_u:
                cutoff = min(cutoff, m.start())
                break
    return html_text[:cutoff]


# ---------------------------------------------------------------------------
# VinScan.ge & Bid Rider thumbnail parsers
# ---------------------------------------------------------------------------

def parse_vinscan_html(
    html_text: str,
    *,
    expected_vin: str | None = None,
    expected_lot_id: str | None = None,
) -> dict[str, Any]:
    """Parse VinScan.ge SSR HTML and extract verified primary + fallback thumbnail URLs."""
    vin_u = expected_vin.strip().upper() if expected_vin else None
    desc = _extract_meta_content(html_text, attr_name="name", attr_value="description")
    page_lot_id = _extract_page_lot_id(html_text, desc)

    if expected_lot_id and page_lot_id and page_lot_id != expected_lot_id:
        return {
            "status": "lot_mismatch",
            "found_lot_id": page_lot_id,
            "thumb_url": None,
            "thumb_fallback_url": None,
            "reason": f"VinScan page shows lot {page_lot_id}, expected {expected_lot_id}",
        }

    proxy_candidate: str | None = None
    og_img = _extract_meta_content(html_text, attr_name="property", attr_value="og:image")
    if og_img and "/api/img/" in og_img:
        proxy_candidate = _normalize_vinscan_proxy_url(og_img, width=400)

    if not proxy_candidate:
        vin_low = vin_u.lower() if vin_u else ""
        for path_q in _API_IMG_RE.findall(html_text):
            if vin_low and vin_low not in path_q.lower():
                continue
            cand = _normalize_vinscan_proxy_url(path_q, width=400)
            if cand:
                proxy_candidate = cand
                break

    if not proxy_candidate:
        is_skeleton = bool(desc and _GENERIC_SKELETON_RE.search(desc))
        return {
            "status": "skeleton_or_rate_limited" if is_skeleton else "not_found",
            "found_lot_id": page_lot_id,
            "thumb_url": None,
            "thumb_fallback_url": None,
            "reason": (
                "VinScan.ge returned generic SSR skeleton (rate-limited or not SSR-hydrated)"
                if is_skeleton
                else "No vehicle photo found on VinScan.ge page"
            ),
        }

    if vin_u:
        vin_low = vin_u.lower()
        in_url = vin_low in proxy_candidate.lower()
        in_desc = bool(desc and vin_low in desc.lower())
        if not in_url and not in_desc:
            return {
                "status": "vin_mismatch",
                "found_lot_id": page_lot_id,
                "thumb_url": None,
                "thumb_fallback_url": None,
                "reason": f"VinScan photo URL/description does not match VIN {vin_u}",
            }

    if expected_lot_id and not page_lot_id:
        prefix, raw_num = expected_lot_id.split("-", 1) if "-" in expected_lot_id else (None, expected_lot_id)
        if not _contains_lot_number(html_text, raw_num, platform_prefix=prefix):
            return {
                "status": "lot_unconfirmed",
                "found_lot_id": None,
                "thumb_url": None,
                "thumb_fallback_url": None,
                "reason": f"Could not confirm lot_id {expected_lot_id} on VinScan.ge page",
            }

    upstream_url = _derive_upstream_thumb_url(proxy_candidate)
    if upstream_url and (not expected_lot_id or reg.validate_thumb_ref(upstream_url, expected_lot_id=expected_lot_id) is None):
        return {
            "status": "ok",
            "found_lot_id": page_lot_id or expected_lot_id,
            "thumb_url": upstream_url,
            "thumb_fallback_url": proxy_candidate,
            "source": "upstream+vinscan",
        }

    return {
        "status": "ok",
        "found_lot_id": page_lot_id or expected_lot_id,
        "thumb_url": proxy_candidate,
        "thumb_fallback_url": None,
        "source": "vinscan",
    }


def _collect_bid_rider_carstat_matches(
    html_text: str,
    *,
    vin_u: str | None,
    expected_lot_id: str | None,
) -> tuple[set[str], dict[tuple[int, str], str]]:
    found_lot_ids: set[str] = set()
    carstat_by_idx: dict[tuple[int, str], str] = {}
    for m in _CARSTAT_IMG_RE.finditer(html_text):
        auc = m.group(1).lower()
        lot_num = m.group(2)
        m_vin = m.group(3).upper()
        photo_idx = int(m.group(4))
        cand_lid = ("0-" if auc == "iaai" else "1-") + lot_num
        if vin_u and m_vin != vin_u:
            continue
        found_lot_ids.add(cand_lid)
        if expected_lot_id and cand_lid != expected_lot_id:
            continue
        url = html.unescape(m.group(0))
        if is_allowed_download_url(url):
            carstat_by_idx[(photo_idx, url)] = url
    return found_lot_ids, carstat_by_idx


def _extract_bid_rider_upstream_thumb(scoped_html: str, expected_lot_id: str | None) -> str | None:
    if not expected_lot_id or expected_lot_id.startswith("1-"):
        for raw_c in _COPART_ANY_IMG_RE.findall(scoped_html):
            cleaned = html.unescape(raw_c)
            m = _COPART_IMG_RE.match(cleaned)
            cand = f"{m.group(1)}_ful.jpg{m.group(3) or ''}" if m else cleaned
            if reg.validate_thumb_ref(cand, expected_lot_id=expected_lot_id) is None:
                return cand
    if not expected_lot_id or expected_lot_id.startswith("0-"):
        for raw_i in _IAAI_ANY_IMG_RE.findall(scoped_html):
            cleaned = html.unescape(raw_i)
            key = _extract_iaai_image_key(cleaned)
            if key:
                q = urllib.parse.urlencode({"imageKeys": key, "width": "400", "height": "300"})
                cand = f"https://vis.iaai.com/resizer?{q}"
                if reg.validate_thumb_ref(cand, expected_lot_id=expected_lot_id) is None:
                    return cand
    return None


def parse_bid_rider_html(
    html_text: str,
    *,
    expected_vin: str | None = None,
    expected_lot_id: str | None = None,
) -> dict[str, Any]:
    """Parse Bid Rider (`bid-rider.com/en/vin/<VIN>`) SSR HTML as secondary source."""
    vin_u = expected_vin.strip().upper() if expected_vin else None
    prefix, raw_num = (
        expected_lot_id.split("-", 1) if (expected_lot_id and "-" in expected_lot_id) else (None, expected_lot_id)
    )

    found_lot_ids, carstat_by_idx = _collect_bid_rider_carstat_matches(
        html_text, vin_u=vin_u, expected_lot_id=expected_lot_id,
    )
    best_download_url: str | None = None
    for (pidx, _u), url in sorted(carstat_by_idx.items(), key=lambda kv: (kv[0][0], kv[0][1])):
        if best_download_url is None or pidx == 1:
            best_download_url = url
            if pidx == 1:
                break

    scoped_html = _scope_bid_rider_main_html(html_text, vin_u)
    if expected_lot_id:
        if found_lot_ids and expected_lot_id not in found_lot_ids:
            return {
                "status": "lot_mismatch",
                "found_lot_id": sorted(found_lot_ids)[0],
                "thumb_url": None,
                "thumb_fallback_url": None,
                "download_url": None,
                "reason": f"Bid Rider shows lot {sorted(found_lot_ids)[0]}, expected {expected_lot_id}",
            }
        if not found_lot_ids and (not raw_num or not _contains_lot_number(scoped_html, raw_num, platform_prefix=prefix)):
            return {
                "status": "not_found",
                "found_lot_id": None,
                "thumb_url": None,
                "thumb_fallback_url": None,
                "download_url": None,
                "reason": f"Lot {expected_lot_id} not confirmed on Bid Rider page",
            }

    vin_confirmed = (not vin_u) or (vin_u in scoped_html.upper())
    upstream_url = _extract_bid_rider_upstream_thumb(scoped_html, expected_lot_id) if vin_confirmed else None
    if upstream_url:
        return {
            "status": "ok",
            "found_lot_id": expected_lot_id or (sorted(found_lot_ids)[0] if found_lot_ids else None),
            "thumb_url": upstream_url,
            "thumb_fallback_url": None,
            "download_url": best_download_url,
            "source": "bid_rider_upstream",
        }

    if best_download_url:
        return {
            "status": "download_fallback_only",
            "found_lot_id": expected_lot_id or (sorted(found_lot_ids)[0] if found_lot_ids else None),
            "thumb_url": None,
            "thumb_fallback_url": None,
            "download_url": best_download_url,
            "source": "bid_rider_carstat",
        }

    return {
        "status": "not_found",
        "found_lot_id": None,
        "thumb_url": None,
        "thumb_fallback_url": None,
        "download_url": None,
        "reason": "No matching photo found on Bid Rider page",
    }


# ---------------------------------------------------------------------------
# High-resolution gallery parsers (used by TRIAGE `fetch-photos`)
# ---------------------------------------------------------------------------

def parse_vinscan_gallery_html(
    html_text: str,
    *,
    expected_vin: str | None = None,
    expected_lot_id: str | None = None,
    iaai_width: int = 1600,
    iaai_height: int = 1200,
    proxy_width: int = 1200,
) -> dict[str, Any]:
    """Parse VinScan.ge SSR HTML and extract the full ordered high-res photo gallery for a lot."""
    vin_u = expected_vin.strip().upper() if expected_vin else None
    vin_low = vin_u.lower() if vin_u else ""
    desc = _extract_meta_content(html_text, attr_name="name", attr_value="description")
    page_lot_id = _extract_page_lot_id(html_text, desc)

    if expected_lot_id and page_lot_id and page_lot_id != expected_lot_id:
        return {
            "status": "lot_mismatch",
            "found_lot_id": page_lot_id,
            "photos": [],
            "source": "vinscan",
            "reason": f"VinScan page shows lot {page_lot_id}, expected {expected_lot_id}",
        }

    raw_candidates: list[str] = []
    og_img = _extract_meta_content(html_text, attr_name="property", attr_value="og:image")
    if og_img and "/api/img/" in og_img:
        raw_candidates.append(og_img)
    raw_candidates.extend(_API_IMG_RE.findall(html_text))

    seen_src: dict[str, tuple[int, int, str]] = {}
    order = 0
    for raw_u in raw_candidates:
        norm = _normalize_vinscan_proxy_url(raw_u, width=proxy_width)
        if not norm or (vin_low and vin_low not in norm.lower()):
            continue
        parsed = urllib.parse.urlparse(norm)
        qs = urllib.parse.parse_qs(parsed.query, keep_blank_values=False)
        src = (qs.get("src") or [""])[0].strip()
        if not src or src in seen_src:
            continue
        idx_m = _VINSCAN_INDEX_RE.search(parsed.path)
        photo_idx = int(idx_m.group(1)) if idx_m else 10**6 + order
        seen_src[src] = (photo_idx, order, norm)
        order += 1

    if not seen_src:
        is_skeleton = bool(desc and _GENERIC_SKELETON_RE.search(desc))
        return {
            "status": "skeleton_or_rate_limited" if is_skeleton else "not_found",
            "found_lot_id": page_lot_id,
            "photos": [],
            "source": "vinscan",
            "reason": (
                "VinScan.ge returned generic SSR skeleton (rate-limited or not SSR-hydrated)"
                if is_skeleton
                else "No matching vehicle gallery photos found on VinScan.ge page"
            ),
        }

    if expected_lot_id and not page_lot_id:
        prefix, raw_num = expected_lot_id.split("-", 1) if "-" in expected_lot_id else (None, expected_lot_id)
        if not _contains_lot_number(html_text, raw_num, platform_prefix=prefix):
            return {
                "status": "lot_unconfirmed",
                "found_lot_id": None,
                "photos": [],
                "source": "vinscan",
                "reason": f"Could not confirm lot_id {expected_lot_id} on VinScan.ge page",
            }

    ordered = sorted(seen_src.values(), key=lambda x: (x[0], x[1]))
    photos: list[dict[str, Any]] = []
    for pos, (photo_idx, _ord, proxy_url) in enumerate(ordered, 1):
        upstream_urls = _derive_upstream_gallery_urls(
            proxy_url, iaai_width=iaai_width, iaai_height=iaai_height,
        )
        urls: list[str] = []
        for u in (*upstream_urls, proxy_url):
            if u and u not in urls:
                urls.append(u)
        photos.append({
            "index": photo_idx if photo_idx < 10**6 else pos,
            "urls": urls,
            "source": "vinscan",
        })

    return {
        "status": "ok",
        "found_lot_id": page_lot_id or expected_lot_id,
        "photos": photos,
        "source": "vinscan",
    }


def _collect_bid_rider_upstream_gallery(
    scoped_html: str,
    *,
    expected_lot_id: str | None,
    iaai_width: int,
    iaai_height: int,
) -> list[dict[str, Any]]:
    upstream_photos: list[dict[str, Any]] = []
    if not expected_lot_id or expected_lot_id.startswith("1-"):
        seen_copart: set[str] = set()
        for raw_c in _COPART_ANY_IMG_RE.findall(scoped_html):
            cleaned = html.unescape(raw_c)
            m = _COPART_IMG_RE.match(cleaned)
            if not m:
                continue
            prefix, variant, suffix = m.group(1), m.group(2).lower(), m.group(3) or ""
            key = f"{prefix}:{variant == 'vhrs'}"
            if key in seen_copart:
                continue
            seen_copart.add(key)
            urls = (
                [f"{prefix}_vhrs.jpg{suffix}"]
                if variant == "vhrs"
                else [f"{prefix}_hrs.jpg{suffix}", f"{prefix}_ful.jpg{suffix}"]
            )
            urls = [u for u in urls if is_allowed_thumb_url(u)]
            if urls:
                upstream_photos.append({
                    "index": len(upstream_photos) + 1,
                    "urls": urls,
                    "source": "bid_rider_upstream",
                })
    if not upstream_photos and (not expected_lot_id or expected_lot_id.startswith("0-")):
        seen_iaai: set[str] = set()
        for raw_i in _IAAI_ANY_IMG_RE.findall(scoped_html):
            cleaned = html.unescape(raw_i)
            key = _extract_iaai_image_key(cleaned)
            if not key or key in seen_iaai:
                continue
            seen_iaai.add(key)
            q = urllib.parse.urlencode({
                "imageKeys": key,
                "width": str(int(iaai_width)),
                "height": str(int(iaai_height)),
            })
            cand = f"https://vis.iaai.com/resizer?{q}"
            if is_allowed_thumb_url(cand):
                upstream_photos.append({
                    "index": len(upstream_photos) + 1,
                    "urls": [cand],
                    "source": "bid_rider_upstream",
                })
    return upstream_photos


def parse_bid_rider_gallery_html(
    html_text: str,
    *,
    expected_vin: str | None = None,
    expected_lot_id: str | None = None,
    iaai_width: int = 1600,
    iaai_height: int = 1200,
) -> dict[str, Any]:
    """Parse Bid Rider (`bid-rider.com/en/vin/<VIN>`) SSR HTML for all verified gallery photos."""
    vin_u = expected_vin.strip().upper() if expected_vin else None
    prefix, raw_num = (
        expected_lot_id.split("-", 1) if (expected_lot_id and "-" in expected_lot_id) else (None, expected_lot_id)
    )
    found_lot_ids, carstat_by_idx = _collect_bid_rider_carstat_matches(
        html_text, vin_u=vin_u, expected_lot_id=expected_lot_id,
    )
    scoped_html = _scope_bid_rider_main_html(html_text, vin_u)

    if expected_lot_id:
        if found_lot_ids and expected_lot_id not in found_lot_ids:
            return {
                "status": "lot_mismatch",
                "found_lot_id": sorted(found_lot_ids)[0],
                "photos": [],
                "source": "bid_rider",
                "reason": f"Bid Rider shows lot {sorted(found_lot_ids)[0]}, expected {expected_lot_id}",
            }
        if not found_lot_ids and (not raw_num or not _contains_lot_number(scoped_html, raw_num, platform_prefix=prefix)):
            return {
                "status": "not_found",
                "found_lot_id": None,
                "photos": [],
                "source": "bid_rider",
                "reason": f"Lot {expected_lot_id} not confirmed on Bid Rider page",
            }

    vin_confirmed = (not vin_u) or (vin_u in scoped_html.upper())
    upstream_photos = (
        _collect_bid_rider_upstream_gallery(
            scoped_html,
            expected_lot_id=expected_lot_id,
            iaai_width=iaai_width,
            iaai_height=iaai_height,
        )
        if vin_confirmed
        else []
    )

    carstat_photos: list[dict[str, Any]] = []
    seen_carstat_idx: set[int] = set()
    for (pidx, _u), url in sorted(carstat_by_idx.items(), key=lambda kv: (kv[0][0], kv[0][1])):
        if pidx in seen_carstat_idx:
            continue
        seen_carstat_idx.add(pidx)
        carstat_photos.append({"index": pidx, "urls": [url], "source": "bid_rider_carstat"})

    resolved_lid = expected_lot_id or (sorted(found_lot_ids)[0] if found_lot_ids else None)
    if carstat_photos and len(carstat_photos) >= len(upstream_photos):
        return {"status": "ok", "found_lot_id": resolved_lid, "photos": carstat_photos, "source": "bid_rider"}
    if upstream_photos:
        return {"status": "ok", "found_lot_id": resolved_lid, "photos": upstream_photos, "source": "bid_rider"}
    return {
        "status": "not_found",
        "found_lot_id": None,
        "photos": [],
        "source": "bid_rider",
        "reason": "No matching gallery photos found on Bid Rider page",
    }


# ---------------------------------------------------------------------------
# Hardened HTTPS client (redirect allowlist, size caps, CSP parity)
# ---------------------------------------------------------------------------

class _DisallowedRedirectError(urllib.error.URLError):
    """Raised when an HTTP redirect points outside the permitted host/scheme allowlist."""


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    def __init__(self, url_allowed: Callable[[str], bool]) -> None:
        super().__init__()
        self._url_allowed = url_allowed

    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> Any:
        resolved = urllib.parse.urljoin(req.full_url, newurl)
        if not self._url_allowed(resolved):
            raise _DisallowedRedirectError(f"Blocked redirect to disallowed URL: {resolved}")
        return super().redirect_request(req, fp, code, msg, headers, resolved)


def _build_safe_opener(url_allowed: Callable[[str], bool]) -> urllib.request.OpenerDirector:
    return urllib.request.build_opener(_SafeRedirectHandler(url_allowed))


def _is_https_host_in(url: str, hosts: frozenset[str]) -> bool:
    parsed = urllib.parse.urlparse(url)
    return parsed.scheme == "https" and (parsed.hostname or "").lower() in hosts


def _http_get_text(
    url: str,
    *,
    allowed_hosts: frozenset[str],
    timeout: float = DEFAULT_TIMEOUT_SEC,
    max_bytes: int = MAX_HTML_BYTES,
) -> tuple[int, str]:
    if not _is_https_host_in(url, allowed_hosts):
        raise ValueError(f"Disallowed SSR source URL: {url!r}")
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
        },
        method="GET",
    )
    opener = _build_safe_opener(lambda u: _is_https_host_in(u, allowed_hosts))
    try:
        with opener.open(req, timeout=timeout) as resp:
            status = getattr(resp, "status", 200)
            raw = resp.read(max_bytes)
            return int(status), raw.decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        body = ""
        try:
            body = exc.read(4096).decode("utf-8", errors="replace")
        except Exception:
            pass
        return int(exc.code), body


def default_fetch_vinscan_html(vin: str, *, timeout: float = DEFAULT_TIMEOUT_SEC) -> tuple[int, str]:
    url = f"{VINSCAN_BASE_URL}/vin/{urllib.parse.quote(vin.strip().upper())}"
    return _http_get_text(url, allowed_hosts=VINSCAN_ALLOWED_HOSTS, timeout=timeout)


def default_fetch_bid_rider_html(vin: str, *, timeout: float = DEFAULT_TIMEOUT_SEC) -> tuple[int, str]:
    url = f"{BID_RIDER_BASE_URL}/en/vin/{urllib.parse.quote(vin.strip().upper())}"
    return _http_get_text(url, allowed_hosts=BID_RIDER_ALLOWED_HOSTS, timeout=timeout)


def default_fetch_bytes(
    url: str,
    *,
    timeout: float = DEFAULT_TIMEOUT_SEC,
    max_bytes: int = MAX_IMAGE_DOWNLOAD_BYTES,
) -> bytes:
    if not is_allowed_download_url(url):
        raise ValueError(f"Disallowed image download URL: {url!r}")
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
        },
        method="GET",
    )
    opener = _build_safe_opener(is_allowed_download_url)
    with opener.open(req, timeout=timeout) as resp:
        final_url = str(resp.geturl() or url)
        if not is_allowed_download_url(final_url):
            raise _DisallowedRedirectError(f"Final download URL outside allowlist: {final_url}")
        raw = resp.read(max_bytes + 1)
        if len(raw) > max_bytes:
            raise ValueError(f"Image response exceeds {max_bytes} bytes: {url}")
        return raw


def probe_image_url(url: str, *, timeout: float = 10.0) -> str:
    """Probe an external thumbnail URL and classify outcome as `'ok'`, `'missing'`, or `'transient_error'`.

    - `'ok'`: HTTP 200/206 `image/*` on CSP-allowed host (including redirects), non-empty, valid raster bytes.
    - `'missing'`: definitive absence/invalidity (disallowed URL/redirect, HTTP 404/410,
      `Content-Length: 0`, non-image `Content-Type`, or HTML/error bytes).
    - `'transient_error'`: timeout, DNS/connection error, and all other HTTP error codes
      (400, 401, 403, 429, all 5xx including Cloudflare 520-530).
    """
    if not is_allowed_thumb_url(url):
        return "missing"
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
    }
    opener = _build_safe_opener(is_allowed_thumb_url)
    for method, extra in (("HEAD", {}), ("GET", {"Range": "bytes=0-63"})):
        req = urllib.request.Request(url, headers={**headers, **extra}, method=method)
        try:
            with opener.open(req, timeout=timeout) as resp:
                final_url = str(resp.geturl() or url)
                if not is_allowed_thumb_url(final_url):
                    return "missing"
                status = int(getattr(resp, "status", 200))
                ctype = str(resp.headers.get("Content-Type") or "").lower()
                if status not in (200, 206) or not ctype.startswith("image/"):
                    if method == "HEAD":
                        continue
                    return "missing"
                cl_raw = resp.headers.get("Content-Length")
                if cl_raw is not None:
                    try:
                        if int(str(cl_raw).strip()) <= 0:
                            return "missing"
                    except ValueError:
                        pass
                if method == "HEAD":
                    return "ok"
                sample = resp.read(64)
                if not sample:
                    return "missing"
                if len(sample) >= 12 and detect_image_ext(sample) is None:
                    return "missing"
                return "ok"
        except _DisallowedRedirectError:
            return "missing"
        except urllib.error.HTTPError as exc:
            if method == "HEAD" and exc.code in (403, 405, 501):
                continue
            if exc.code in _DEFINITIVE_MISSING_HTTP_CODES:
                return "missing"
            return "transient_error"
        except Exception:
            return "transient_error"
    return "missing"


def default_verify_image_url(url: str, *, timeout: float = 10.0) -> bool:
    """Confirm an external thumbnail URL returns HTTP 200/206 image/* without violating CSP host allowlist."""
    return probe_image_url(url, timeout=timeout) == "ok"


# ---------------------------------------------------------------------------
# Batch resilience helpers (shared rate limiter, circuit breaker, VIN cache)
# ---------------------------------------------------------------------------

class RateLimiter:
    """Thread-safe global minimum-interval rate limiter across worker threads."""

    def __init__(self, min_interval_sec: float) -> None:
        self._interval = max(0.0, float(min_interval_sec))
        self._lock = threading.Lock()
        self._next_allowed = 0.0

    def wait(self) -> None:
        if self._interval <= 0.0:
            return
        with self._lock:
            now = time.monotonic()
            sleep_for = self._next_allowed - now
            if sleep_for > 0:
                self._next_allowed += self._interval
            else:
                self._next_allowed = now + self._interval
                sleep_for = 0.0
        if sleep_for > 0:
            time.sleep(sleep_for)


class HostCircuitBreaker:
    """Three-state (`closed` -> `open` -> `half_open`) per-host circuit breaker with cooldown recovery."""

    def __init__(
        self,
        threshold: int = DEFAULT_CIRCUIT_THRESHOLD,
        *,
        cooldown_sec: float = DEFAULT_CIRCUIT_COOLDOWN_SEC,
        max_reopens: int = DEFAULT_CIRCUIT_MAX_REOPENS,
    ) -> None:
        self._threshold = max(1, int(threshold))
        self._cooldown_sec = max(0.0, float(cooldown_sec))
        self._max_reopens = max(1, int(max_reopens))
        self._lock = threading.Lock()
        self._states: dict[str, dict[str, Any]] = {}

    def _slot(self, host: str) -> dict[str, Any]:
        slot = self._states.get(host)
        if slot is None:
            slot = {"mode": "closed", "failures": 0, "opened_at": 0.0, "reopens": 0}
            self._states[host] = slot
        return slot

    def is_open(self, host: str) -> bool:
        with self._lock:
            return self._slot(host)["mode"] in ("open", "exhausted")

    def can_probe(self, host: str) -> bool:
        with self._lock:
            return self._slot(host)["mode"] == "open"

    def remaining_cooldown(self, host: str) -> float:
        with self._lock:
            slot = self._slot(host)
            if slot["mode"] != "open":
                return 0.0
            elapsed = time.monotonic() - float(slot["opened_at"])
            return max(0.0, self._cooldown_sec - elapsed)

    def try_acquire(self, host: str) -> bool:
        """Return True if a request is allowed; transitions `open` -> `half_open` after cooldown."""
        with self._lock:
            slot = self._slot(host)
            mode = slot["mode"]
            if mode == "closed":
                return True
            if mode == "open":
                if (time.monotonic() - float(slot["opened_at"])) >= self._cooldown_sec:
                    slot["mode"] = "half_open"
                    return True
                return False
            return False

    def record_success(self, host: str) -> None:
        with self._lock:
            slot = self._slot(host)
            slot["mode"] = "closed"
            slot["failures"] = 0
            slot["reopens"] = 0

    def record_transient_failure(self, host: str) -> bool:
        with self._lock:
            slot = self._slot(host)
            if slot["mode"] == "half_open":
                slot["reopens"] = int(slot["reopens"]) + 1
                if slot["reopens"] >= self._max_reopens:
                    slot["mode"] = "exhausted"
                else:
                    slot["mode"] = "open"
                    slot["opened_at"] = time.monotonic()
                return True
            slot["failures"] = int(slot["failures"]) + 1
            if slot["failures"] >= self._threshold:
                slot["mode"] = "open"
                slot["opened_at"] = time.monotonic()
                return True
            return False


class VinHtmlCache:
    """Thread-safe per-run cache deduplicating `(host, vin)` SSR HTML fetches across relist lots."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._entries: dict[tuple[str, str], tuple[int, str] | Exception] = {}
        self._inflight: dict[tuple[str, str], threading.Event] = {}

    def get_or_fetch(
        self,
        host: str,
        vin: str,
        fetcher: HtmlFetcherFn,
    ) -> tuple[int, str]:
        key = (host, vin.strip().upper())
        while True:
            with self._lock:
                if key in self._entries:
                    cached = self._entries[key]
                    if isinstance(cached, Exception):
                        raise cached
                    return cached
                ev = self._inflight.get(key)
                if ev is None:
                    ev = threading.Event()
                    self._inflight[key] = ev
                    owner = True
                    break
                owner = False
            if not owner:
                ev.wait()

        try:
            result = fetcher(key[1])
        except Exception as exc:
            with self._lock:
                self._entries[key] = exc
                self._inflight.pop(key, None)
                ev.set()
            raise
        with self._lock:
            self._entries[key] = result
            self._inflight.pop(key, None)
            ev.set()
        return result
