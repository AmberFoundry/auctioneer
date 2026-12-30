#!/usr/bin/env python3
"""Stdlib-only thumbnail resolver (VinScan.ge SSR + upstream CDN) and WebP fallback CLI.

Resolution pipeline per lot:
  1. Primary (zero bytes in repo, no browser, no Cloudflare):
     Fetch `https://vinscan.ge/vin/<VIN>` SSR HTML, verify the displayed auction &
     lot number match `lot_id` (protecting against relist photo mismatch), and
     extract both:
       - clean watermark-free upstream thumbnail (`vis.iaai.com/resizer` for IAAI,
         `cs.copart.com/..._ful.jpg` for Copart), and
       - Cloudflare-cached WebP fallback (`vinscan.ge/api/img/...&w=400`).
     When `--verify` is enabled (default), probe image URLs via HTTP and promote
     the VinScan WebP URL if the upstream auction photo has expired.
  2. Default fallback (when a lot is missing on VinScan.ge/Bid Rider, lot_id mismatches,
     or external URLs fail verification):
     Convert a supplied local image (or browser-extracted data URL) into a compact
     <=400px WebP saved at `docs/thumbs/<lot_id>.webp` (stored in card as
     `media.thumb_url: "thumbs/<lot_id>.webp"`).

Subcommands:
  resolve      Resolve thumbnails for registry lots via VinScan.ge / Bid Rider (optional --fallback-dir, emits modified_files).
  import-webp  Convert & attach local fallback image(s) as `docs/thumbs/<lot_id>.webp` (emits modified_files).
  audit        Audit thumbnail URLs/files across registry/lots/ and docs/thumbs/.
"""

from __future__ import annotations

import argparse
import base64
import concurrent.futures
import html
import json
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import defaultdict
from pathlib import Path
from typing import Any, Callable

SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT_DEFAULT = SCRIPT_DIR.parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import registry as reg  # noqa: E402

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_AUDIT_FAIL = 5

ALLOWED_THUMB_HOSTS = reg.ALLOWED_THUMB_HOSTS
LOCAL_THUMB_RE = reg.LOCAL_THUMB_RE
validate_thumb_ref = reg.validate_thumb_ref
VINSCAN_BASE_URL = "https://vinscan.ge"
BID_RIDER_BASE_URL = "https://bid-rider.com"
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)
DEFAULT_TIMEOUT_SEC = 15.0
DEFAULT_WORKERS = 2
DEFAULT_DELAY_SEC = 0.25
DEFAULT_WEBP_MAX_WIDTH = 400
DEFAULT_WEBP_QUALITY = 78

_META_TAG_RE = re.compile(r"<meta\b[^>]*>", re.I)
_ATTR_RE = re.compile(r'([a-zA-Z0-9_:-]+)\s*=\s*(?:"([^"]*)"|\'([^\']*)\')')
_DESC_LOT_RE = re.compile(
    r"\b(IAAI|Copart)\s+(?:ლოტი|lot|#|№|·|•)?\s*([0-9]{6,10})\b",
    re.I,
)
_GENERIC_SKELETON_RE = re.compile(r"უფასო VIN შემოწმება:\s*Copart და IAAI", re.I)
_COPART_IMG_RE = re.compile(r"^(https://cs\.copart\.com/.+?)_(hrs|ful|thb)\.jpg(\?.*)?$", re.I)
_COPART_GALLERY_IMG_RE = re.compile(r"^(https://cs\.copart\.com/.+?)_(vhrs|hrs|ful|thb)\.jpg(\?.*)?$", re.I)
_COPART_ANY_IMG_RE = re.compile(r"https://cs\.copart\.com/[^\"'\s<>]+_(?:hrs|ful|thb)\.jpg(?:\?[^\"'\s<>]*)?", re.I)
_COPART_ANY_GALLERY_IMG_RE = re.compile(r"https://cs\.copart\.com/[^\"'\s<>]+_(?:vhrs|hrs|ful|thb)\.jpg(?:\?[^\"'\s<>]*)?", re.I)
_IAAI_ANY_IMG_RE = re.compile(r"https://vis\.iaai\.com/[^\"'\s<>]+", re.I)
_CARSTAT_IMG_RE = re.compile(
    r"https://[a-z0-9.-]*carstat\.dev/(copart|iaai)/[^\"'\s<>]+?/([0-9]{6,10})/([A-HJ-NPR-Z0-9]{17})-(\d+)[^\"'\s<>]*\.(?:webp|jpg|jpeg)",
    re.I,
)
_API_IMG_RE = re.compile(r'(?:https://vinscan\.ge)?(/api/img/[^"\'\s<>]+)', re.I)
_VINSCAN_INDEX_RE = re.compile(r"-(\d+)\.(?:webp|jpg|jpeg|png)$", re.I)
_DATA_URL_RE = re.compile(r"^data:image/([a-zA-Z0-9.+-]+);base64,(.+)$", re.S)

HtmlFetcherFn = Callable[[str], tuple[int, str]]
UrlVerifierFn = Callable[[str], bool]
BytesFetcherFn = Callable[[str], bytes]


def _is_webp_bytes(data: bytes) -> bool:
    return len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP"


def detect_image_ext(data: bytes) -> str | None:
    """Detect raster image file extension from magic bytes, rejecting HTML/error payloads."""
    if not data or len(data) < 12:
        return None
    if data[:3] == b"\xff\xd8\xff":
        return ".jpg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return ".png"
    if _is_webp_bytes(data):
        return ".webp"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return ".gif"
    return None


# ---------------------------------------------------------------------------
# VinScan.ge SSR HTML parsing & URL construction
# ---------------------------------------------------------------------------

def _extract_meta_content(html_text: str, *, attr_name: str, attr_value: str) -> str | None:
    target = attr_value.lower()
    for tag in _META_TAG_RE.findall(html_text):
        attrs: dict[str, str] = {}
        for m in _ATTR_RE.finditer(tag):
            attrs[m.group(1).lower()] = html.unescape(m.group(2) if m.group(2) is not None else (m.group(3) or ""))
        if attrs.get(attr_name.lower(), "").lower() == target and attrs.get("content"):
            return attrs["content"].strip()
    return None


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
    return urllib.parse.urlunparse(("https", "vinscan.ge", parsed.path, "", new_query, ""))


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
        sqs = urllib.parse.parse_qs(sp.query, keep_blank_values=False)
        img_key = (sqs.get("imageKey") or sqs.get("imageKeys") or [None])[0]
        if img_key:
            q = urllib.parse.urlencode({
                "imageKeys": img_key,
                "width": str(int(iaai_width)),
                "height": str(int(iaai_height)),
            })
            return f"https://vis.iaai.com/resizer?{q}"
        return None

    if host == "cs.copart.com":
        m = _COPART_IMG_RE.match(src)
        if m:
            # Store canonical `_ful.jpg` (960x720, sharp on lot.html); board table derives `_thb.jpg` (144x108)
            suffix = m.group(3) or ""
            return f"{m.group(1)}_ful.jpg{suffix}"
        if sp.scheme == "https" and sp.path:
            return src
        return None

    return None


def _extract_page_lot_id(html_text: str, description: str | None) -> str | None:
    for text in (description or "", html_text[:60000]):
        m = _DESC_LOT_RE.search(text)
        if m:
            auction = m.group(1).upper()
            raw_num = m.group(2)
            prefix = "0" if auction == "IAAI" else "1"
            return f"{prefix}-{raw_num}"
    return None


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

    # Reject if VinScan page clearly belongs to a different auction round / relist lot_id
    if expected_lot_id and page_lot_id and page_lot_id != expected_lot_id:
        return {
            "status": "lot_mismatch",
            "found_lot_id": page_lot_id,
            "thumb_url": None,
            "thumb_fallback_url": None,
            "reason": f"VinScan page shows lot {page_lot_id}, expected {expected_lot_id}",
        }

    # Find VinScan /api/img/... URL (prefer og:image, fallback to first /api/img/ in HTML)
    proxy_candidate: str | None = None
    og_img = _extract_meta_content(html_text, attr_name="property", attr_value="og:image")
    if og_img and "/api/img/" in og_img:
        proxy_candidate = _normalize_vinscan_proxy_url(og_img, width=400)

    if not proxy_candidate:
        vin_low = vin_u.lower() if vin_u else ""
        matches = _API_IMG_RE.findall(html_text)
        # Prefer URL containing the expected VIN so we never grab a "Similar vehicles" card photo
        for path_q in matches:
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

    # Extra guard: if expected_vin was supplied, confirm VIN appears in the image URL or description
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

    # If expected_lot_id was supplied and page_lot_id couldn't be parsed at all, check raw numeric ID in HTML
    if expected_lot_id and not page_lot_id:
        raw_num = expected_lot_id.split("-", 1)[1] if "-" in expected_lot_id else expected_lot_id
        if raw_num not in html_text:
            return {
                "status": "lot_unconfirmed",
                "found_lot_id": None,
                "thumb_url": None,
                "thumb_fallback_url": None,
                "reason": f"Could not confirm lot_id {expected_lot_id} on VinScan.ge page",
            }

    upstream_url = _derive_upstream_thumb_url(proxy_candidate)
    if upstream_url:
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


def parse_bid_rider_html(
    html_text: str,
    *,
    expected_vin: str | None = None,
    expected_lot_id: str | None = None,
) -> dict[str, Any]:
    """Parse Bid Rider (`bid-rider.com/en/vin/<VIN>`) SSR HTML as secondary source."""
    vin_u = expected_vin.strip().upper() if expected_vin else None
    raw_num = expected_lot_id.split("-", 1)[1] if (expected_lot_id and "-" in expected_lot_id) else expected_lot_id

    # Check carstat.dev URLs (including og:image) which carry explicit auction/lot_id/VIN/photo_index
    carstat_matches = list(_CARSTAT_IMG_RE.finditer(html_text))
    found_lot_ids: set[str] = set()
    best_download_url: str | None = None
    for m in carstat_matches:
        auc = m.group(1).lower()
        lot_num = m.group(2)
        m_vin = m.group(3).upper()
        photo_idx = m.group(4)
        cand_lid = ("0-" if auc == "iaai" else "1-") + lot_num
        if vin_u and m_vin != vin_u:
            continue
        found_lot_ids.add(cand_lid)
        if expected_lot_id and cand_lid != expected_lot_id:
            continue
        if best_download_url is None or photo_idx == "1":
            best_download_url = html.unescape(m.group(0))
            if photo_idx == "1":
                break

    # Verify lot_id match (protect against relist photo mismatch)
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
        if not found_lot_ids and raw_num and raw_num not in html_text:
            return {
                "status": "not_found",
                "found_lot_id": None,
                "thumb_url": None,
                "thumb_fallback_url": None,
                "download_url": None,
                "reason": f"Lot {expected_lot_id} not confirmed on Bid Rider page",
            }

    # Prefer direct watermark-free upstream auction CDN URLs (cs.copart.com / vis.iaai.com)
    upstream_url: str | None = None
    if not expected_lot_id or expected_lot_id.startswith("1-"):
        coparts = _COPART_ANY_IMG_RE.findall(html_text)
        if coparts:
            m = _COPART_IMG_RE.match(html.unescape(coparts[0]))
            upstream_url = f"{m.group(1)}_ful.jpg{m.group(3) or ''}" if m else html.unescape(coparts[0])
    if upstream_url is None and (not expected_lot_id or expected_lot_id.startswith("0-")):
        iaais = _IAAI_ANY_IMG_RE.findall(html_text)
        for raw_i in iaais:
            cleaned = html.unescape(raw_i)
            sp = urllib.parse.urlparse(cleaned)
            sqs = urllib.parse.parse_qs(sp.query, keep_blank_values=False)
            key = (sqs.get("imageKey") or sqs.get("imageKeys") or [None])[0]
            if key:
                q = urllib.parse.urlencode({"imageKeys": key, "width": "400", "height": "300"})
                upstream_url = f"https://vis.iaai.com/resizer?{q}"
                break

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
        sqs = urllib.parse.parse_qs(sp.query, keep_blank_values=False)
        img_key = (sqs.get("imageKey") or sqs.get("imageKeys") or [None])[0]
        if img_key:
            q = urllib.parse.urlencode({
                "imageKeys": img_key,
                "width": str(int(iaai_width)),
                "height": str(int(iaai_height)),
            })
            return [f"https://vis.iaai.com/resizer?{q}"]
        return []

    if host == "cs.copart.com":
        m = _COPART_GALLERY_IMG_RE.match(src)
        if m:
            prefix, variant, suffix = m.group(1), m.group(2).lower(), m.group(3) or ""
            if variant == "vhrs":
                return [f"{prefix}_vhrs.jpg{suffix}"]
            return [f"{prefix}_hrs.jpg{suffix}", f"{prefix}_ful.jpg{suffix}"]
        if sp.scheme == "https" and sp.path:
            return [src]
        return []

    return []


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
        if not norm:
            continue
        if vin_low and vin_low not in norm.lower():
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
        raw_num = expected_lot_id.split("-", 1)[1] if "-" in expected_lot_id else expected_lot_id
        if raw_num not in html_text:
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
            proxy_url,
            iaai_width=iaai_width,
            iaai_height=iaai_height,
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
    raw_num = expected_lot_id.split("-", 1)[1] if (expected_lot_id and "-" in expected_lot_id) else expected_lot_id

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
        carstat_by_idx[(photo_idx, url)] = url

    if expected_lot_id:
        if found_lot_ids and expected_lot_id not in found_lot_ids:
            return {
                "status": "lot_mismatch",
                "found_lot_id": sorted(found_lot_ids)[0],
                "photos": [],
                "source": "bid_rider",
                "reason": f"Bid Rider shows lot {sorted(found_lot_ids)[0]}, expected {expected_lot_id}",
            }
        if not found_lot_ids and raw_num and raw_num not in html_text:
            return {
                "status": "not_found",
                "found_lot_id": None,
                "photos": [],
                "source": "bid_rider",
                "reason": f"Lot {expected_lot_id} not confirmed on Bid Rider page",
            }

    upstream_photos: list[dict[str, Any]] = []
    if not expected_lot_id or expected_lot_id.startswith("1-"):
        seen_copart: set[str] = set()
        for raw_c in _COPART_ANY_GALLERY_IMG_RE.findall(html_text):
            cleaned = html.unescape(raw_c)
            m = _COPART_GALLERY_IMG_RE.match(cleaned)
            if not m:
                continue
            prefix, variant, suffix = m.group(1), m.group(2).lower(), m.group(3) or ""
            key = f"{prefix}:{variant == 'vhrs'}"
            if key in seen_copart:
                continue
            seen_copart.add(key)
            urls = [f"{prefix}_vhrs.jpg{suffix}"] if variant == "vhrs" else [f"{prefix}_hrs.jpg{suffix}", f"{prefix}_ful.jpg{suffix}"]
            upstream_photos.append({
                "index": len(upstream_photos) + 1,
                "urls": urls,
                "source": "bid_rider_upstream",
            })
    if not upstream_photos and (not expected_lot_id or expected_lot_id.startswith("0-")):
        seen_iaai: set[str] = set()
        for raw_i in _IAAI_ANY_IMG_RE.findall(html_text):
            cleaned = html.unescape(raw_i)
            sp = urllib.parse.urlparse(cleaned)
            sqs = urllib.parse.parse_qs(sp.query, keep_blank_values=False)
            key = (sqs.get("imageKey") or sqs.get("imageKeys") or [None])[0]
            if not key or key in seen_iaai:
                continue
            seen_iaai.add(key)
            q = urllib.parse.urlencode({
                "imageKeys": key,
                "width": str(int(iaai_width)),
                "height": str(int(iaai_height)),
            })
            upstream_photos.append({
                "index": len(upstream_photos) + 1,
                "urls": [f"https://vis.iaai.com/resizer?{q}"],
                "source": "bid_rider_upstream",
            })

    carstat_photos: list[dict[str, Any]] = []
    seen_carstat_idx: set[int] = set()
    for (pidx, _u), url in sorted(carstat_by_idx.items(), key=lambda kv: (kv[0][0], kv[0][1])):
        if pidx in seen_carstat_idx:
            continue
        seen_carstat_idx.add(pidx)
        carstat_photos.append({
            "index": pidx,
            "urls": [url],
            "source": "bid_rider_carstat",
        })

    # Prefer carstat when it carries at least as many unique photos because URLs bind (lot_id, VIN, index)
    if carstat_photos and len(carstat_photos) >= len(upstream_photos):
        return {
            "status": "ok",
            "found_lot_id": expected_lot_id or (sorted(found_lot_ids)[0] if found_lot_ids else None),
            "photos": carstat_photos,
            "source": "bid_rider",
        }
    if upstream_photos:
        return {
            "status": "ok",
            "found_lot_id": expected_lot_id or (sorted(found_lot_ids)[0] if found_lot_ids else None),
            "photos": upstream_photos,
            "source": "bid_rider",
        }

    return {
        "status": "not_found",
        "found_lot_id": None,
        "photos": [],
        "source": "bid_rider",
        "reason": "No matching gallery photos found on Bid Rider page",
    }


# ---------------------------------------------------------------------------
# Network helpers (stdlib urllib, graceful degradation)
# ---------------------------------------------------------------------------

def default_fetch_vinscan_html(vin: str, *, timeout: float = DEFAULT_TIMEOUT_SEC) -> tuple[int, str]:
    url = f"{VINSCAN_BASE_URL}/vin/{urllib.parse.quote(vin.strip().upper())}"
    return _http_get_text(url, timeout=timeout)


def default_fetch_bid_rider_html(vin: str, *, timeout: float = DEFAULT_TIMEOUT_SEC) -> tuple[int, str]:
    url = f"{BID_RIDER_BASE_URL}/en/vin/{urllib.parse.quote(vin.strip().upper())}"
    return _http_get_text(url, timeout=timeout)


def _http_get_text(url: str, *, timeout: float = DEFAULT_TIMEOUT_SEC) -> tuple[int, str]:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
        },
        method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status = getattr(resp, "status", 200)
            body = resp.read().decode("utf-8", errors="replace")
            return int(status), body
    except urllib.error.HTTPError as exc:
        body = ""
        try:
            body = exc.read(4096).decode("utf-8", errors="replace")
        except Exception:
            pass
        return int(exc.code), body


def default_fetch_bytes(url: str, *, timeout: float = DEFAULT_TIMEOUT_SEC) -> bytes:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
        },
        method="GET",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def default_verify_image_url(url: str, *, timeout: float = 10.0) -> bool:
    """Confirm that an external thumbnail URL returns HTTP 200/206 with an image/* Content-Type."""
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
    }
    for method, extra in (("HEAD", {}), ("GET", {"Range": "bytes=0-63"})):
        req = urllib.request.Request(url, headers={**headers, **extra}, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                status = int(getattr(resp, "status", 200))
                ctype = str(resp.headers.get("Content-Type") or "").lower()
                if status in (200, 206) and ctype.startswith("image/"):
                    return True
                if method == "HEAD":
                    continue
                return False
        except urllib.error.HTTPError as exc:
            if method == "HEAD" and exc.code in (403, 405, 501):
                continue
            return False
        except Exception:
            return False
    return False


def resolve_lot_thumb(
    lot_id: str,
    vin: str,
    *,
    prefer_source: str = "upstream",
    verify: bool = True,
    use_bid_rider_fallback: bool = True,
    timeout: float = DEFAULT_TIMEOUT_SEC,
    fetcher: HtmlFetcherFn | None = None,
    bid_rider_fetcher: HtmlFetcherFn | None = None,
    verifier: UrlVerifierFn | None = None,
) -> dict[str, Any]:
    """Resolve thumbnail URLs for a single (lot_id, vin) via VinScan.ge, then Bid Rider."""
    fetch_fn = fetcher or (lambda v: default_fetch_vinscan_html(v, timeout=timeout))
    br_fetch_fn = bid_rider_fetcher or (lambda v: default_fetch_bid_rider_html(v, timeout=timeout))
    verify_fn = verifier or (lambda u: default_verify_image_url(u, timeout=min(timeout, 10.0)))

    vinscan_fail: dict[str, Any] | None = None
    try:
        http_status, html_text = fetch_fn(vin)
    except Exception as exc:
        vinscan_fail = {
            "lot_id": lot_id,
            "vin": vin.upper(),
            "status": "network_error",
            "thumb_url": None,
            "thumb_fallback_url": None,
            "reason": f"{type(exc).__name__}: {exc}",
        }
        http_status, html_text = 0, ""

    if vinscan_fail is None:
        if http_status == 404:
            vinscan_fail = {
                "lot_id": lot_id,
                "vin": vin.upper(),
                "status": "not_found",
                "thumb_url": None,
                "thumb_fallback_url": None,
                "reason": "VinScan.ge returned HTTP 404",
            }
        elif http_status != 200:
            vinscan_fail = {
                "lot_id": lot_id,
                "vin": vin.upper(),
                "status": "http_error",
                "thumb_url": None,
                "thumb_fallback_url": None,
                "reason": f"VinScan.ge returned HTTP {http_status}",
            }
        else:
            parsed = parse_vinscan_html(html_text, expected_vin=vin, expected_lot_id=lot_id)
            if parsed["status"] == "ok":
                primary = parsed["thumb_url"]
                fallback = parsed["thumb_fallback_url"]
                if prefer_source == "vinscan" and fallback:
                    primary, fallback = fallback, primary

                if not verify:
                    return {
                        "lot_id": lot_id,
                        "vin": vin.upper(),
                        "status": "ok",
                        "thumb_url": primary,
                        "thumb_fallback_url": fallback,
                        "source": "vinscan",
                        "verified": False,
                    }
                if primary and verify_fn(primary):
                    return {
                        "lot_id": lot_id,
                        "vin": vin.upper(),
                        "status": "ok",
                        "thumb_url": primary,
                        "thumb_fallback_url": fallback,
                        "source": "vinscan",
                        "verified": True,
                    }
                if fallback and verify_fn(fallback):
                    return {
                        "lot_id": lot_id,
                        "vin": vin.upper(),
                        "status": "ok",
                        "thumb_url": fallback,
                        "thumb_fallback_url": None,
                        "source": "vinscan",
                        "verified": True,
                        "promoted_fallback": True,
                    }
                vinscan_fail = {
                    "lot_id": lot_id,
                    "vin": vin.upper(),
                    "status": "image_unavailable",
                    "thumb_url": None,
                    "thumb_fallback_url": None,
                    "reason": "Resolved VinScan image URLs failed HTTP image verification",
                }
            else:
                vinscan_fail = {"lot_id": lot_id, "vin": vin.upper(), **parsed}

    # Secondary SSR source: Bid Rider (open HTTP without Cloudflare; gives clean upstream URL or downloadable carstat WebP)
    if use_bid_rider_fallback and (vinscan_fail or {}).get("status") != "network_error":
        try:
            br_status, br_html = br_fetch_fn(vin)
            if br_status == 200:
                br_parsed = parse_bid_rider_html(br_html, expected_vin=vin, expected_lot_id=lot_id)
                if br_parsed["status"] == "ok" and br_parsed.get("thumb_url"):
                    if not verify or verify_fn(br_parsed["thumb_url"]):
                        return {
                            "lot_id": lot_id,
                            "vin": vin.upper(),
                            "status": "ok",
                            "thumb_url": br_parsed["thumb_url"],
                            "thumb_fallback_url": None,
                            "source": "bid_rider",
                            "verified": bool(verify),
                        }
                if br_parsed.get("download_url"):
                    return {
                        "lot_id": lot_id,
                        "vin": vin.upper(),
                        "status": "download_fallback_only",
                        "thumb_url": None,
                        "thumb_fallback_url": None,
                        "download_url": br_parsed["download_url"],
                        "reason": (vinscan_fail or {}).get("reason") or "Upstream CDN expired; Bid Rider archive image available for local WebP fallback",
                    }
        except Exception:
            pass

    return vinscan_fail or {
        "lot_id": lot_id,
        "vin": vin.upper(),
        "status": "not_found",
        "thumb_url": None,
        "thumb_fallback_url": None,
        "reason": "Thumbnail not resolved",
    }


# ---------------------------------------------------------------------------
# Default fallback: local compact WebP generator (`docs/thumbs/<lot_id>.webp`)
# ---------------------------------------------------------------------------

def convert_to_webp(
    input_path: Path,
    output_path: Path,
    *,
    max_width: int = DEFAULT_WEBP_MAX_WIDTH,
    quality: int = DEFAULT_WEBP_QUALITY,
) -> Path:
    """Convert any local raster image into a compact resized WebP (<= max_width px)."""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    raw_in = input_path.read_bytes()

    # 1) Try ffmpeg (widely available on Windows/Linux/macOS, preserves aspect ratio without upscaling)
    ffmpeg_bin = shutil.which("ffmpeg")
    if ffmpeg_bin:
        vf = f"scale='min({int(max_width)},iw)':-2"
        proc = subprocess.run(
            [
                ffmpeg_bin,
                "-y",
                "-loglevel",
                "error",
                "-i",
                str(input_path),
                "-frames:v",
                "1",
                "-vf",
                vf,
                "-c:v",
                "libwebp",
                "-quality",
                str(int(quality)),
                "-compression_level",
                "6",
                str(output_path),
            ],
            capture_output=True,
            text=True,
        )
        if proc.returncode == 0 and output_path.is_file() and _is_webp_bytes(output_path.read_bytes()):
            return output_path

    # 2) Try cwebp
    cwebp_bin = shutil.which("cwebp")
    if cwebp_bin:
        proc = subprocess.run(
            [
                cwebp_bin,
                "-quiet",
                "-q",
                str(int(quality)),
                "-resize",
                str(int(max_width)),
                "0",
                str(input_path),
                "-o",
                str(output_path),
            ],
            capture_output=True,
            text=True,
        )
        if proc.returncode == 0 and output_path.is_file() and _is_webp_bytes(output_path.read_bytes()):
            return output_path

    # 3) Try Pillow (optional)
    try:
        from PIL import Image  # type: ignore

        with Image.open(input_path) as im:
            if im.width > max_width:
                new_h = max(1, int(round(im.height * (max_width / im.width))))
                im = im.resize((max_width, new_h), Image.Resampling.LANCZOS)
            if im.mode not in ("RGB", "RGBA"):
                im = im.convert("RGB")
            im.save(output_path, format="WEBP", quality=int(quality), method=6)
        if output_path.is_file() and _is_webp_bytes(output_path.read_bytes()):
            return output_path
    except ImportError:
        pass

    # 4) If input is already valid WebP (e.g. from browser canvas.toDataURL('image/webp')), store directly
    if _is_webp_bytes(raw_in):
        output_path.write_bytes(raw_in)
        return output_path

    raise RuntimeError(
        "No WebP encoder available (checked ffmpeg, cwebp, Pillow) and input is not already WebP"
    )


def save_local_webp_from_bytes(
    repo_root: Path,
    lot_id: str,
    raw_bytes: bytes,
    *,
    ext: str = "webp",
    max_width: int = DEFAULT_WEBP_MAX_WIDTH,
    quality: int = DEFAULT_WEBP_QUALITY,
) -> tuple[str, int]:
    """Convert raw downloaded image bytes into compact `docs/thumbs/<lot_id>.webp`."""
    if not reg.LOT_ID_RE.fullmatch(lot_id):
        raise ValueError(f"Invalid lot_id: {lot_id!r}")
    rel_ref = f"thumbs/{lot_id}.webp"
    out_path = repo_root / "docs" / rel_ref
    with tempfile.TemporaryDirectory(prefix="auctioneer-thumb-") as td:
        tmp_in = Path(td) / f"{lot_id}.{ext}"
        tmp_in.write_bytes(raw_bytes)
        convert_to_webp(tmp_in, out_path, max_width=max_width, quality=quality)
    return rel_ref, out_path.stat().st_size


def save_local_webp_fallback(
    repo_root: Path,
    lot_id: str,
    source: Path | str,
    *,
    max_width: int = DEFAULT_WEBP_MAX_WIDTH,
    quality: int = DEFAULT_WEBP_QUALITY,
) -> tuple[str, int]:
    """Save a local WebP thumbnail into `docs/thumbs/<lot_id>.webp`.

    `source` may be a file path or a `data:image/...;base64,...` string.
    Returns `(relative_ref, size_bytes)`, e.g. `("thumbs/0-46506882.webp", 18420)`.
    """
    if not reg.LOT_ID_RE.fullmatch(lot_id):
        raise ValueError(f"Invalid lot_id: {lot_id!r}")
    rel_ref = f"thumbs/{lot_id}.webp"
    out_path = repo_root / "docs" / rel_ref

    if isinstance(source, str) and source.startswith("data:image/"):
        m = _DATA_URL_RE.match(source.strip())
        if not m:
            raise ValueError(f"Malformed image data URL for {lot_id}")
        ext = m.group(1).lower().replace("jpeg", "jpg")
        raw_bytes = base64.b64decode(m.group(2))
        if ext == "webp" and _is_webp_bytes(raw_bytes) and len(raw_bytes) <= 60_000:
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_bytes(raw_bytes)
            return rel_ref, len(raw_bytes)
        with tempfile.TemporaryDirectory(prefix="auctioneer-thumb-") as td:
            tmp_in = Path(td) / f"{lot_id}.{ext}"
            tmp_in.write_bytes(raw_bytes)
            convert_to_webp(tmp_in, out_path, max_width=max_width, quality=quality)
        return rel_ref, out_path.stat().st_size

    in_path = Path(source)
    if not in_path.is_file():
        raise FileNotFoundError(f"Fallback image not found: {in_path}")
    convert_to_webp(in_path, out_path, max_width=max_width, quality=quality)
    return rel_ref, out_path.stat().st_size


def _find_fallback_file(fallback_dir: Path | None, lot_id: str) -> Path | None:
    if fallback_dir is None or not fallback_dir.is_dir():
        return None
    for ext in (".webp", ".jpg", ".jpeg", ".png"):
        cand = fallback_dir / f"{lot_id}{ext}"
        if cand.is_file():
            return cand
    return None


# ---------------------------------------------------------------------------
# Batch resolution across registry lots
# ---------------------------------------------------------------------------

def resolve_registry_thumbs(
    repo_root: Path,
    *,
    lot_ids: list[str] | None = None,
    line_filter: str | None = None,
    active_only: bool = False,
    refresh: bool = False,
    prefer_source: str = "upstream",
    verify: bool = True,
    workers: int = DEFAULT_WORKERS,
    delay: float = DEFAULT_DELAY_SEC,
    timeout: float = DEFAULT_TIMEOUT_SEC,
    fallback_dir: Path | None = None,
    write: bool = False,
    use_bid_rider_fallback: bool = True,
    fetcher: HtmlFetcherFn | None = None,
    bid_rider_fetcher: HtmlFetcherFn | None = None,
    verifier: UrlVerifierFn | None = None,
    bytes_fetcher: BytesFetcherFn | None = None,
) -> dict[str, Any]:
    vehicles = reg.load_all_vehicles(repo_root)
    lots = reg.load_all_lots(repo_root)
    lots_by_vin: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for lobj in lots.values():
        lots_by_vin[str(lobj["vin"]).upper()].append(lobj)

    selected: list[dict[str, Any]] = []
    filter_set = set(lot_ids) if lot_ids else None
    for lid in sorted(lots.keys()):
        lot = lots[lid]
        if filter_set is not None and lid not in filter_set:
            continue
        if line_filter and lot.get("line") != line_filter:
            continue
        if active_only and (lot.get("auction_state") in reg.FINAL_AUCTION_STATES or lot.get("decision") == "rejected"):
            continue
        media = lot.get("media") or {}
        if not refresh and media.get("thumb_url"):
            continue
        selected.append(lot)

    resolved: list[dict[str, Any]] = []
    fallback_local: list[dict[str, Any]] = []
    missing: list[dict[str, Any]] = []
    dl_fn = bytes_fetcher or (lambda u: default_fetch_bytes(u, timeout=timeout))

    def _work(idx_lot: tuple[int, dict[str, Any]]) -> tuple[dict[str, Any], dict[str, Any]]:
        idx, lot_obj = idx_lot
        if delay > 0 and idx > 0:
            time.sleep(delay)
        res = resolve_lot_thumb(
            str(lot_obj["lot_id"]),
            str(lot_obj["vin"]),
            prefer_source=prefer_source,
            verify=verify,
            use_bid_rider_fallback=use_bid_rider_fallback,
            timeout=timeout,
            fetcher=fetcher,
            bid_rider_fetcher=bid_rider_fetcher,
            verifier=verifier,
        )
        return lot_obj, res

    if selected:
        max_w = max(1, min(int(workers), len(selected)))
        indexed = list(enumerate(selected))
        if max_w == 1:
            outcomes = [_work(pair) for pair in indexed]
        else:
            with concurrent.futures.ThreadPoolExecutor(max_workers=max_w) as pool:
                outcomes = list(pool.map(_work, indexed))
    else:
        outcomes = []

    now_iso = reg.utc_now_iso()
    modified_files: set[str] = set()
    for lot_obj, res in outcomes:
        lid = str(lot_obj["lot_id"])
        vin = str(lot_obj["vin"]).upper()
        lpath = reg.lot_card_path(repo_root, str(lot_obj["line"]), lid)
        wpath = repo_root / "docs" / "thumbs" / f"{lid}.webp"
        if res["status"] == "ok" and res.get("thumb_url"):
            if write:
                old_l = lpath.read_text(encoding="utf-8") if lpath.exists() else None
                media_src = "bid_rider" if res.get("source") == "bid_rider" else "vinscan"
                lot_obj["media"] = {
                    "thumb_url": res["thumb_url"],
                    "thumb_fallback_url": res.get("thumb_fallback_url"),
                    "source": media_src,
                    "resolved_at": now_iso,
                }
                reg.save_lot_card(repo_root, lot_obj, vehicles.get(vin), sibling_lots=lots_by_vin.get(vin, []))
                if lpath.exists() and lpath.read_text(encoding="utf-8") != old_l:
                    modified_files.add(lpath.relative_to(repo_root).as_posix())
            resolved.append(res)
            continue

        # Default fallback: check local fallback_dir, existing docs/thumbs/<lid>.webp, or downloadable archive image -> local WebP
        fb_file = _find_fallback_file(fallback_dir, lid)
        existing_local = wpath
        if fb_file is not None:
            if write:
                old_w = wpath.read_bytes() if wpath.is_file() else None
                old_l = lpath.read_text(encoding="utf-8") if lpath.exists() else None
                rel_ref, size_b = save_local_webp_fallback(repo_root, lid, fb_file)
                lot_obj["media"] = {
                    "thumb_url": rel_ref,
                    "thumb_fallback_url": None,
                    "source": "local_webp",
                    "resolved_at": now_iso,
                }
                reg.save_lot_card(repo_root, lot_obj, vehicles.get(vin), sibling_lots=lots_by_vin.get(vin, []))
                if wpath.is_file() and wpath.read_bytes() != old_w:
                    modified_files.add(f"docs/thumbs/{lid}.webp")
                if lpath.exists() and lpath.read_text(encoding="utf-8") != old_l:
                    modified_files.add(lpath.relative_to(repo_root).as_posix())
            else:
                rel_ref, size_b = f"thumbs/{lid}.webp", fb_file.stat().st_size
            fallback_local.append({
                "lot_id": lid,
                "vin": vin,
                "thumb_url": rel_ref,
                "size_bytes": size_b,
                "source_status": res["status"],
            })
        elif existing_local.is_file():
            rel_ref = f"thumbs/{lid}.webp"
            if write:
                old_l = lpath.read_text(encoding="utf-8") if lpath.exists() else None
                lot_obj["media"] = {
                    "thumb_url": rel_ref,
                    "thumb_fallback_url": None,
                    "source": "local_webp",
                    "resolved_at": now_iso,
                }
                reg.save_lot_card(repo_root, lot_obj, vehicles.get(vin), sibling_lots=lots_by_vin.get(vin, []))
                if lpath.exists() and lpath.read_text(encoding="utf-8") != old_l:
                    modified_files.add(lpath.relative_to(repo_root).as_posix())
            fallback_local.append({
                "lot_id": lid,
                "vin": vin,
                "thumb_url": rel_ref,
                "size_bytes": existing_local.stat().st_size,
                "source_status": res["status"],
                "reused_existing_webp": True,
            })
        elif res.get("download_url"):
            try:
                raw_img = dl_fn(str(res["download_url"]))
                ext = "webp" if str(res["download_url"]).lower().endswith(".webp") else "jpg"
                if write:
                    old_w = wpath.read_bytes() if wpath.is_file() else None
                    old_l = lpath.read_text(encoding="utf-8") if lpath.exists() else None
                    rel_ref, size_b = save_local_webp_from_bytes(repo_root, lid, raw_img, ext=ext)
                    lot_obj["media"] = {
                        "thumb_url": rel_ref,
                        "thumb_fallback_url": None,
                        "source": "local_webp",
                        "resolved_at": now_iso,
                    }
                    reg.save_lot_card(repo_root, lot_obj, vehicles.get(vin), sibling_lots=lots_by_vin.get(vin, []))
                    if wpath.is_file() and wpath.read_bytes() != old_w:
                        modified_files.add(f"docs/thumbs/{lid}.webp")
                    if lpath.exists() and lpath.read_text(encoding="utf-8") != old_l:
                        modified_files.add(lpath.relative_to(repo_root).as_posix())
                else:
                    rel_ref, size_b = f"thumbs/{lid}.webp", len(raw_img)
                fallback_local.append({
                    "lot_id": lid,
                    "vin": vin,
                    "thumb_url": rel_ref,
                    "size_bytes": size_b,
                    "source_status": res["status"],
                    "downloaded_to_webp": True,
                })
            except Exception as exc:
                missing.append({
                    "lot_id": lid,
                    "vin": vin,
                    "line": lot_obj.get("line"),
                    "auction_state": lot_obj.get("auction_state"),
                    "decision": lot_obj.get("decision"),
                    "url": lot_obj.get("url"),
                    "status": res["status"],
                    "reason": f"Fallback download failed: {exc}",
                })
        else:
            missing.append({
                "lot_id": lid,
                "vin": vin,
                "line": lot_obj.get("line"),
                "auction_state": lot_obj.get("auction_state"),
                "decision": lot_obj.get("decision"),
                "url": lot_obj.get("url"),
                "status": res["status"],
                "reason": res.get("reason"),
            })

    return {
        "status": "ok",
        "selected_count": len(selected),
        "resolved_count": len(resolved),
        "fallback_local_count": len(fallback_local),
        "missing_count": len(missing),
        "written": bool(write),
        "resolved": resolved,
        "fallback_local": fallback_local,
        "missing": missing,
        "modified_files": sorted(modified_files),
        "commit_subject": f"Thumbs resolve: {len(resolved)} external, {len(fallback_local)} local",
        "commit_body": (
            f"Selected: {len(selected)}, resolved: {len(resolved)}, "
            f"fallback_local: {len(fallback_local)}, missing: {len(missing)}"
        ),
    }


# ---------------------------------------------------------------------------
# CLI subcommands
# ---------------------------------------------------------------------------

def cmd_resolve(args: argparse.Namespace) -> int:
    repo_root = Path(args.repo_root).resolve()
    lot_ids = [t.strip() for t in re.split(r"[,\s]+", args.lots.strip()) if t.strip()] if args.lots else None
    fb_dir = Path(args.fallback_dir).resolve() if args.fallback_dir else None
    report = resolve_registry_thumbs(
        repo_root,
        lot_ids=lot_ids,
        line_filter=args.line,
        active_only=bool(args.active_only),
        refresh=bool(args.refresh),
        prefer_source=args.prefer,
        verify=not args.no_verify,
        workers=args.workers,
        delay=args.delay,
        timeout=args.timeout,
        fallback_dir=fb_dir,
        write=bool(args.write),
    )
    if args.out:
        out_p = Path(args.out)
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")
    summary = {k: v for k, v in report.items() if k != "resolved"}
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return EXIT_OK


def cmd_import_webp(args: argparse.Namespace) -> int:
    repo_root = Path(args.repo_root).resolve()
    vehicles = reg.load_all_vehicles(repo_root)
    lots = reg.load_all_lots(repo_root)
    lots_by_vin: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for lobj in lots.values():
        lots_by_vin[str(lobj["vin"]).upper()].append(lobj)

    sources: dict[str, Path | str] = {}
    if args.lot and args.image:
        sources[args.lot.strip()] = Path(args.image)
    if args.dir:
        src_dir = Path(args.dir)
        for p in sorted(src_dir.iterdir()):
            if p.is_file() and p.suffix.lower() in (".webp", ".jpg", ".jpeg", ".png") and reg.LOT_ID_RE.fullmatch(p.stem):
                sources[p.stem] = p
    if args.manifest:
        raw_m = json.loads(Path(args.manifest).read_text(encoding="utf-8"))
        if not isinstance(raw_m, dict):
            print("[error] Manifest must be a JSON object mapping lot_id -> path or data URL", file=sys.stderr)
            return EXIT_ERROR
        for lid, val in raw_m.items():
            if isinstance(val, str) and val.strip():
                sources[str(lid).strip()] = val.strip()

    if not sources:
        print("[error] No fallback images specified (use --lot/--image, --dir, or --manifest)", file=sys.stderr)
        return EXIT_ERROR

    now_iso = reg.utc_now_iso()
    imported: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    modified_files: set[str] = set()
    for lid, src in sorted(sources.items()):
        if lid not in lots:
            skipped.append({"lot_id": lid, "reason": "not found in registry/lots/"})
            continue
        lot_obj = lots[lid]
        vin = str(lot_obj["vin"]).upper()
        if args.write:
            wpath = repo_root / "docs" / "thumbs" / f"{lid}.webp"
            old_w = wpath.read_bytes() if wpath.is_file() else None
            lpath = reg.lot_card_path(repo_root, str(lot_obj["line"]), lid)
            old_l = lpath.read_text(encoding="utf-8") if lpath.exists() else None
            rel_ref, size_b = save_local_webp_fallback(
                repo_root,
                lid,
                src,
                max_width=args.max_width,
                quality=args.quality,
            )
            lot_obj["media"] = {
                "thumb_url": rel_ref,
                "thumb_fallback_url": None,
                "source": "local_webp",
                "resolved_at": now_iso,
            }
            reg.save_lot_card(repo_root, lot_obj, vehicles.get(vin), sibling_lots=lots_by_vin.get(vin, []))
            if wpath.is_file() and wpath.read_bytes() != old_w:
                modified_files.add(f"docs/thumbs/{lid}.webp")
            if lpath.exists() and lpath.read_text(encoding="utf-8") != old_l:
                modified_files.add(lpath.relative_to(repo_root).as_posix())
        else:
            if not reg.LOT_ID_RE.fullmatch(lid):
                raise ValueError(f"Invalid lot_id: {lid!r}")
            rel_ref = f"thumbs/{lid}.webp"
            if isinstance(src, str) and src.startswith("data:image/"):
                m = _DATA_URL_RE.match(src.strip())
                if not m:
                    raise ValueError(f"Malformed image data URL for {lid}")
                size_b = len(base64.b64decode(m.group(2)))
            else:
                in_path = Path(src)
                if not in_path.is_file():
                    raise FileNotFoundError(f"Fallback image not found: {in_path}")
                size_b = in_path.stat().st_size
        imported.append({"lot_id": lid, "thumb_url": rel_ref, "size_bytes": size_b})

    report = {
        "status": "ok",
        "written": bool(args.write),
        "imported_count": len(imported),
        "imported": imported,
        "skipped": skipped,
        "modified_files": sorted(modified_files),
        "commit_subject": f"Thumbs import-webp: {len(imported)} local",
        "commit_body": f"Imported: {len(imported)}, skipped: {len(skipped)}",
    }
    payload = json.dumps(report, ensure_ascii=False, indent=2) + "\n"
    if getattr(args, "out", None):
        out_p = Path(args.out)
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(payload, encoding="utf-8", newline="\n")
    print(payload, end="")
    return EXIT_OK


def cmd_audit(args: argparse.Namespace) -> int:
    repo_root = Path(args.repo_root).resolve()
    lots = reg.load_all_lots(repo_root)
    errors: list[str] = []
    warnings: list[str] = []
    referenced_local: set[str] = set()
    counts = {"total_lots": len(lots), "external": 0, "local_webp": 0, "missing": 0}

    for lid, lot in sorted(lots.items()):
        lst = lot.get("listing") or {}
        for legacy_k in ("thumb_url", "thumb_fallback_url"):
            if legacy_k in lst:
                errors.append(f"{lot.get('_path', lid)}: forbidden legacy listing.{legacy_k} (must live in lot.media)")
        media = lot.get("media")
        if media is not None and not isinstance(media, dict):
            errors.append(f"{lot.get('_path', lid)}: media must be a mapping or null")
            continue
        m_dict = media or {}
        tu = m_dict.get("thumb_url")
        tf = m_dict.get("thumb_fallback_url")
        msrc = m_dict.get("source")
        if msrc is not None and msrc not in reg.MEDIA_SOURCES:
            errors.append(f"{lot.get('_path', lid)}: media.source invalid `{msrc}`")
        for fld, val in (("thumb_url", tu), ("thumb_fallback_url", tf)):
            err = validate_thumb_ref(val, repo_root=repo_root, check_local_exists=True)
            if err:
                errors.append(f"{lot.get('_path', lid)}: media.{fld}: {err}")
        if not tu:
            counts["missing"] += 1
        elif isinstance(tu, str) and tu.startswith("thumbs/"):
            counts["local_webp"] += 1
            referenced_local.add(tu)
        else:
            counts["external"] += 1
        if isinstance(tf, str) and tf.startswith("thumbs/"):
            referenced_local.add(tf)

    thumbs_dir = repo_root / "docs" / "thumbs"
    if thumbs_dir.exists():
        for p in sorted(thumbs_dir.iterdir()):
            if not p.is_file():
                continue
            rel = f"thumbs/{p.name}"
            if rel not in referenced_local:
                warnings.append(f"Orphan local thumbnail not referenced by any lot: docs/{rel}")

    out = {
        "status": "ok" if not errors else "failed",
        "counts": counts,
        "errors_count": len(errors),
        "warnings_count": len(warnings),
        "errors": errors,
        "warnings": warnings,
    }
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return EXIT_OK if not errors else EXIT_AUDIT_FAIL


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Auctioneer thumbnail resolver (VinScan.ge + local WebP fallback).")
    p.add_argument("--repo-root", default=str(REPO_ROOT_DEFAULT), help="Path to auctioneer repo root")
    sub = p.add_subparsers(dest="command", required=True)

    sp_res = sub.add_parser("resolve", help="Resolve missing lot thumbnails via VinScan.ge SSR HTML")
    sp_res.add_argument("--lots", default=None, help="Comma/space-separated lot_ids")
    sp_res.add_argument("--line", default=None, help="Filter by vehicle line")
    sp_res.add_argument("--active-only", action="store_true", help="Skip sold/won/rejected lots")
    sp_res.add_argument("--refresh", action="store_true", help="Re-resolve lots that already have thumb_url")
    sp_res.add_argument("--prefer", choices=("upstream", "vinscan"), default="upstream", help="Primary URL preference")
    sp_res.add_argument("--no-verify", action="store_true", help="Skip HTTP image verification of resolved URLs")
    sp_res.add_argument("--workers", type=int, default=DEFAULT_WORKERS, help="Parallel HTTP workers (default: 2)")
    sp_res.add_argument("--delay", type=float, default=DEFAULT_DELAY_SEC, help="Polite delay between requests in seconds (default: 0.25)")
    sp_res.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT_SEC, help="HTTP timeout in seconds")
    sp_res.add_argument("--fallback-dir", default=None, help="Directory with fallback <lot_id>.(jpg|png|webp) files")
    sp_res.add_argument("--write", action="store_true", help="Persist resolved thumb_url into registry/lots/")
    sp_res.add_argument("--out", default=None, help="Optional JSON report output path (consumable by git_sync.py publish --zone core --from-report)")
    sp_res.set_defaults(func=cmd_resolve)

    sp_imp = sub.add_parser("import-webp", help="Convert local fallback image(s) to docs/thumbs/<lot_id>.webp")
    sp_imp.add_argument("--lot", default=None, help="Single lot_id (with --image)")
    sp_imp.add_argument("--image", default=None, help="Path to source image for --lot")
    sp_imp.add_argument("--dir", default=None, help="Directory of <lot_id>.(jpg|jpeg|png|webp) files")
    sp_imp.add_argument("--manifest", default=None, help="JSON file mapping lot_id -> image path or data URL")
    sp_imp.add_argument("--max-width", type=int, default=DEFAULT_WEBP_MAX_WIDTH)
    sp_imp.add_argument("--quality", type=int, default=DEFAULT_WEBP_QUALITY)
    sp_imp.add_argument("--write", action="store_true", help="Write WebP files to docs/thumbs/ and update registry/lots/")
    sp_imp.add_argument("--out", default=None, help="Optional JSON report output path (consumable by git_sync.py publish --zone core --from-report)")
    sp_imp.set_defaults(func=cmd_import_webp)

    sp_aud = sub.add_parser("audit", help="Validate thumbnail references across registry/lots/ and docs/thumbs/")
    sp_aud.set_defaults(func=cmd_audit)

    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except Exception as exc:
        print(f"[error] {type(exc).__name__}: {exc}", file=sys.stderr)
        return EXIT_ERROR


if __name__ == "__main__":
    raise SystemExit(main())
