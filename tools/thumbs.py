#!/usr/bin/env python3
"""Single Writer CLI for `lot.media` and local WebP thumbnails (`docs/thumbs/<lot_id>.webp`).

Resolution pipeline per lot:
  1. Primary (zero bytes in repo, no browser, no Cloudflare):
     Fetch `https://vinscan.ge/vin/<VIN>` SSR HTML via `tools/media_sources.py`,
     verify auction & lot_id match (preventing relist photo mismatch), and extract:
       - clean watermark-free upstream thumbnail (`vis.iaai.com/resizer` for IAAI,
         `cs.copart.com/..._ful.jpg` for Copart), and
       - Cloudflare-cached WebP fallback (`vinscan.ge/api/img/...&w=400`).
     When `--verify` is enabled (default), probe URLs with CSP-safe redirect checks
     and promote `thumb_fallback_url` if the upstream photo has expired.
  2. Secondary SSR source (`bid-rider.com/en/vin/<VIN>`):
     Clean upstream CDN URL (`source: "bid_rider"`) or archival `carstat.dev` image.
  3. Local compact WebP fallback (`<= 400px`, `<= 100 KB`, `docs/thumbs/<lot_id>.webp`):
     From `--fallback-dir`, validated existing `docs/thumbs/<lot_id>.webp`, or
     downloaded `carstat.dev` archive image; manual/browser fallback via `import-webp`.

All writes are two-phase and atomic (with byte-for-byte rollback on error) and pass
through `registry.apply_lot_media()` + `registry.CardRenderer`. Never invokes `git`
or mutates `BOARD` / `registry/vehicles/`.

Subcommands:
  resolve        Resolve missing lot thumbnails via VinScan.ge / Bid Rider SSR.
  import-webp    Convert & attach local fallback image(s) as `docs/thumbs/<lot_id>.webp`.
  audit          Validate `lot.media` and `docs/thumbs/` across the registry.
  prune-orphans  Remove unreferenced `docs/thumbs/<lot_id>.webp` files.
"""

from __future__ import annotations

import argparse
import base64
import binascii
import concurrent.futures
import json
import re
import shutil
import subprocess
import sys
import tempfile
import time
from collections import defaultdict
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT_DEFAULT = SCRIPT_DIR.parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import media_sources as ms  # noqa: E402
import registry as reg  # noqa: E402

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_TRANSIENT_FAIL = 2
EXIT_AUDIT_FAIL = 5

DEFAULT_TIMEOUT_SEC = ms.DEFAULT_TIMEOUT_SEC
DEFAULT_WORKERS = 2
DEFAULT_DELAY_SEC = 0.25
DEFAULT_WEBP_MAX_WIDTH = reg.MAX_LOCAL_THUMB_WIDTH
DEFAULT_WEBP_QUALITY = 78
WEBP_SUBPROCESS_TIMEOUT_SEC = 30.0
DEFAULT_SKIP_AUCTION_STATES = frozenset({"sold", "delisted"})

_ALLOWED_DATA_SUBTYPES = frozenset({"webp", "jpeg", "jpg", "png", "gif"})
_DATA_URL_RE = re.compile(r"^data:image/([a-zA-Z0-9.+-]+);base64,(.+)$", re.S)
_TRANSIENT_FAILURE_STATUSES = frozenset({
    "network_error",
    "http_error",
    "skeleton_or_rate_limited",
    "circuit_open",
    "verify_transient_error",
})
_TRANSIENT_HTTP_CODES = frozenset({429, 500, 502, 503, 504})


# ---------------------------------------------------------------------------
# Single-lot SSR resolution cascade
# ---------------------------------------------------------------------------

def _probe_url(verify_fn: ms.UrlVerifierFn, url: str) -> str:
    """Invoke `verify_fn(url)` and normalize to `'ok' | 'missing' | 'transient_error' | 'unverified_false'`."""
    try:
        raw = verify_fn(url)
    except Exception:
        return "transient_error"
    if raw is True or raw == "ok":
        return "ok"
    if raw == "missing":
        return "missing"
    if raw == "transient_error":
        return "transient_error"
    return "unverified_false"


def _verify_vinscan_candidates(
    lot_id: str,
    vin_u: str,
    primary: str | None,
    fallback: str | None,
    *,
    verify_fn: ms.UrlVerifierFn,
    preserve_existing_external: bool,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    p_state = _probe_url(verify_fn, primary) if primary else "missing"
    if p_state == "ok":
        return {
            "lot_id": lot_id,
            "vin": vin_u,
            "status": "ok",
            "thumb_url": primary,
            "thumb_fallback_url": fallback,
            "source": "vinscan",
            "verified": True,
        }, None

    # On --refresh for an existing external URL, do NOT demote primary unless definitively missing (404/410/non-image)
    if preserve_existing_external and p_state != "missing":
        return None, {
            "lot_id": lot_id,
            "vin": vin_u,
            "status": "verify_transient_error",
            "thumb_url": None,
            "thumb_fallback_url": None,
            "reason": "Primary image URL verification did not confirm permanent absence (preserving existing external URL)",
        }

    f_state = _probe_url(verify_fn, fallback) if fallback else "missing"
    if f_state == "ok":
        return {
            "lot_id": lot_id,
            "vin": vin_u,
            "status": "ok",
            "thumb_url": fallback,
            "thumb_fallback_url": None,
            "source": "vinscan",
            "verified": True,
            "promoted_fallback": True,
        }, None

    if (
        (preserve_existing_external and fallback and f_state != "missing")
        or p_state == "transient_error"
        or f_state == "transient_error"
    ):
        return None, {
            "lot_id": lot_id,
            "vin": vin_u,
            "status": "verify_transient_error",
            "thumb_url": None,
            "thumb_fallback_url": None,
            "reason": "Image URL verification failed with transient/indeterminate error",
        }

    return None, {
        "lot_id": lot_id,
        "vin": vin_u,
        "status": "image_unavailable",
        "thumb_url": None,
        "thumb_fallback_url": None,
        "reason": "Resolved VinScan image URLs failed HTTP image verification",
    }


def _resolve_via_vinscan(
    lot_id: str,
    vin_u: str,
    *,
    prefer_source: str,
    verify: bool,
    fetch_fn: ms.HtmlFetcherFn,
    verify_fn: ms.UrlVerifierFn,
    circuit_breaker: ms.HostCircuitBreaker | None,
    preserve_existing_external: bool = False,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    if circuit_breaker and not circuit_breaker.try_acquire("vinscan.ge"):
        return None, {
            "lot_id": lot_id,
            "vin": vin_u,
            "status": "circuit_open",
            "thumb_url": None,
            "thumb_fallback_url": None,
            "reason": "VinScan.ge circuit breaker open after repeated rate-limit/network failures",
        }

    try:
        http_status, html_text = fetch_fn(vin_u)
    except Exception as exc:
        if circuit_breaker:
            circuit_breaker.record_transient_failure("vinscan.ge")
        return None, {
            "lot_id": lot_id,
            "vin": vin_u,
            "status": "network_error",
            "thumb_url": None,
            "thumb_fallback_url": None,
            "reason": f"{type(exc).__name__}: {exc}",
        }

    if http_status == 404:
        if circuit_breaker:
            circuit_breaker.record_success("vinscan.ge")
        return None, {
            "lot_id": lot_id,
            "vin": vin_u,
            "status": "not_found",
            "thumb_url": None,
            "thumb_fallback_url": None,
            "reason": "VinScan.ge returned HTTP 404",
        }
    if http_status != 200:
        if circuit_breaker and http_status in _TRANSIENT_HTTP_CODES:
            circuit_breaker.record_transient_failure("vinscan.ge")
        return None, {
            "lot_id": lot_id,
            "vin": vin_u,
            "status": "http_error",
            "thumb_url": None,
            "thumb_fallback_url": None,
            "reason": f"VinScan.ge returned HTTP {http_status}",
        }

    parsed = ms.parse_vinscan_html(html_text, expected_vin=vin_u, expected_lot_id=lot_id)
    if parsed["status"] == "skeleton_or_rate_limited":
        if circuit_breaker:
            circuit_breaker.record_transient_failure("vinscan.ge")
        return None, {"lot_id": lot_id, "vin": vin_u, **parsed}

    if circuit_breaker:
        circuit_breaker.record_success("vinscan.ge")

    if parsed["status"] != "ok":
        return None, {"lot_id": lot_id, "vin": vin_u, **parsed}

    primary = parsed["thumb_url"]
    fallback = parsed["thumb_fallback_url"]
    if prefer_source == "vinscan" and fallback:
        primary, fallback = fallback, primary

    if not verify:
        return {
            "lot_id": lot_id,
            "vin": vin_u,
            "status": "ok",
            "thumb_url": primary,
            "thumb_fallback_url": fallback,
            "source": "vinscan",
            "verified": False,
        }, None

    return _verify_vinscan_candidates(
        lot_id,
        vin_u,
        primary,
        fallback,
        verify_fn=verify_fn,
        preserve_existing_external=preserve_existing_external,
    )


def _resolve_via_bid_rider(
    lot_id: str,
    vin_u: str,
    *,
    verify: bool,
    br_fetch_fn: ms.HtmlFetcherFn,
    verify_fn: ms.UrlVerifierFn,
    vinscan_reason: str | None,
    circuit_breaker: ms.HostCircuitBreaker | None,
) -> tuple[dict[str, Any] | None, dict[str, str] | None]:
    if circuit_breaker and not circuit_breaker.try_acquire("bid-rider.com"):
        return None, {
            "bid_rider_status": "circuit_open",
            "bid_rider_reason": "Bid Rider circuit breaker open after repeated failures",
        }

    try:
        br_status, br_html = br_fetch_fn(vin_u)
    except Exception as exc:
        if circuit_breaker:
            circuit_breaker.record_transient_failure("bid-rider.com")
        return None, {
            "bid_rider_status": "network_error",
            "bid_rider_reason": f"{type(exc).__name__}: {exc}",
        }

    if br_status != 200:
        if circuit_breaker:
            if br_status == 404:
                circuit_breaker.record_success("bid-rider.com")
            elif br_status in _TRANSIENT_HTTP_CODES:
                circuit_breaker.record_transient_failure("bid-rider.com")
        return None, {
            "bid_rider_status": "not_found" if br_status == 404 else "http_error",
            "bid_rider_reason": f"Bid Rider returned HTTP {br_status}",
        }

    if circuit_breaker:
        circuit_breaker.record_success("bid-rider.com")

    br_parsed = ms.parse_bid_rider_html(br_html, expected_vin=vin_u, expected_lot_id=lot_id)
    if br_parsed["status"] == "ok" and br_parsed.get("thumb_url"):
        if not verify or _probe_url(verify_fn, br_parsed["thumb_url"]) == "ok":
            return {
                "lot_id": lot_id,
                "vin": vin_u,
                "status": "ok",
                "thumb_url": br_parsed["thumb_url"],
                "thumb_fallback_url": None,
                "source": "bid_rider",
                "verified": bool(verify),
            }, None

    if br_parsed.get("download_url"):
        return {
            "lot_id": lot_id,
            "vin": vin_u,
            "status": "download_fallback_only",
            "thumb_url": None,
            "thumb_fallback_url": None,
            "download_url": br_parsed["download_url"],
            "reason": vinscan_reason or "Upstream CDN expired; Bid Rider archive image available for local WebP fallback",
        }, None

    return None, {
        "bid_rider_status": str(br_parsed.get("status") or "not_found"),
        "bid_rider_reason": str(br_parsed.get("reason") or "No matching photo found on Bid Rider"),
    }


def resolve_lot_thumb(
    lot_id: str,
    vin: str,
    *,
    prefer_source: str = "upstream",
    verify: bool = True,
    use_bid_rider_fallback: bool = True,
    timeout: float = DEFAULT_TIMEOUT_SEC,
    fetcher: ms.HtmlFetcherFn | None = None,
    bid_rider_fetcher: ms.HtmlFetcherFn | None = None,
    verifier: ms.UrlVerifierFn | None = None,
    circuit_breaker: ms.HostCircuitBreaker | None = None,
    preserve_existing_external: bool = False,
) -> dict[str, Any]:
    """Resolve thumbnail URLs for a single `(lot_id, vin)` via VinScan.ge, then Bid Rider."""
    vin_u = vin.strip().upper()
    fetch_fn = fetcher or (lambda v: ms.default_fetch_vinscan_html(v, timeout=timeout))
    br_fetch_fn = bid_rider_fetcher or (lambda v: ms.default_fetch_bid_rider_html(v, timeout=timeout))
    verify_fn = verifier or (lambda u: ms.probe_image_url(u, timeout=min(timeout, 10.0)))

    ok_res, vinscan_fail = _resolve_via_vinscan(
        lot_id,
        vin_u,
        prefer_source=prefer_source,
        verify=verify,
        fetch_fn=fetch_fn,
        verify_fn=verify_fn,
        circuit_breaker=circuit_breaker,
        preserve_existing_external=preserve_existing_external,
    )
    if ok_res is not None:
        return ok_res

    vinscan_is_transient = bool(vinscan_fail and vinscan_fail.get("status") in _TRANSIENT_FAILURE_STATUSES)
    br_diag: dict[str, str] | None = None
    if use_bid_rider_fallback:
        br_res, br_diag = _resolve_via_bid_rider(
            lot_id,
            vin_u,
            verify=verify,
            br_fetch_fn=br_fetch_fn,
            verify_fn=verify_fn,
            vinscan_reason=(vinscan_fail or {}).get("reason"),
            circuit_breaker=circuit_breaker,
        )
        if br_res is not None:
            # Never downgrade an existing external URL to local_webp archive on a transient VinScan/verify error
            if preserve_existing_external and vinscan_is_transient and br_res.get("status") == "download_fallback_only":
                br_diag = {
                    "bid_rider_status": "download_fallback_only",
                    "bid_rider_reason": "Bid Rider archive skipped to preserve existing external URL after transient failure",
                }
            else:
                return br_res

    fail = dict(vinscan_fail or {
        "lot_id": lot_id,
        "vin": vin_u,
        "status": "not_found",
        "thumb_url": None,
        "thumb_fallback_url": None,
        "reason": "Thumbnail not resolved",
    })
    if br_diag:
        fail.update(br_diag)
        if fail.get("reason"):
            fail["reason"] = f"{fail['reason']}; {br_diag['bid_rider_reason']}"
        else:
            fail["reason"] = br_diag["bid_rider_reason"]
    return fail


# ---------------------------------------------------------------------------
# Hardened WebP conversion (temp-file encoding, timeouts, dimension & size caps)
# ---------------------------------------------------------------------------

def _validate_webp_params(max_width: int, quality: int) -> None:
    if (
        not isinstance(max_width, int)
        or isinstance(max_width, bool)
        or max_width < 16
        or max_width > reg.MAX_LOCAL_THUMB_WIDTH
    ):
        raise ValueError(f"max_width must be an integer in 16..{reg.MAX_LOCAL_THUMB_WIDTH}, got {max_width!r}")
    if not isinstance(quality, int) or isinstance(quality, bool) or quality < 1 or quality > 100:
        raise ValueError(f"quality must be an integer in 1..100, got {quality!r}")


def _validate_encoded_webp(data: bytes, *, max_width: int) -> None:
    if not reg.is_webp_bytes(data):
        raise RuntimeError("Encoded output is not valid RIFF/WEBP bytes")
    if len(data) > reg.MAX_LOCAL_THUMB_BYTES:
        raise ValueError(
            f"Encoded WebP exceeds {reg.MAX_LOCAL_THUMB_BYTES} byte budget ({len(data)} bytes)"
        )
    dims = reg.read_webp_dimensions(data)
    if dims is None:
        raise ValueError("Encoded WebP has unreadable bitstream dimensions")
    if dims[0] > max_width:
        raise ValueError(
            f"Encoded WebP width {dims[0]}px exceeds max_width={max_width}px"
        )


def _encode_via_ffmpeg(input_path: Path, out_tmp: Path, *, max_width: int, quality: int) -> bytes | None:
    ffmpeg_bin = shutil.which("ffmpeg")
    if not ffmpeg_bin:
        return None
    vf = f"scale='min({int(max_width)},iw)':-2"
    try:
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
                str(out_tmp),
            ],
            capture_output=True,
            text=True,
            timeout=WEBP_SUBPROCESS_TIMEOUT_SEC,
        )
    except subprocess.TimeoutExpired:
        return None
    if proc.returncode == 0 and out_tmp.is_file():
        data = out_tmp.read_bytes()
        if reg.is_webp_bytes(data):
            return data
    return None


def _encode_via_cwebp(
    input_path: Path,
    out_tmp: Path,
    *,
    max_width: int,
    quality: int,
    src_width: int | None,
) -> bytes | None:
    cwebp_bin = shutil.which("cwebp")
    if not cwebp_bin:
        return None
    cmd = [cwebp_bin, "-quiet", "-q", str(int(quality))]
    if src_width is None or src_width > max_width:
        cmd.extend(["-resize", str(int(max_width)), "0"])
    cmd.extend([str(input_path), "-o", str(out_tmp)])
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=WEBP_SUBPROCESS_TIMEOUT_SEC,
        )
    except subprocess.TimeoutExpired:
        return None
    if proc.returncode == 0 and out_tmp.is_file():
        data = out_tmp.read_bytes()
        if reg.is_webp_bytes(data):
            return data
    return None


def _encode_via_pillow(input_path: Path, out_tmp: Path, *, max_width: int, quality: int) -> bytes | None:
    try:
        from PIL import Image  # type: ignore
    except ImportError:
        return None
    try:
        with Image.open(input_path) as im:
            if im.width > max_width:
                new_h = max(1, int(round(im.height * (max_width / im.width))))
                im = im.resize((max_width, new_h), Image.Resampling.LANCZOS)
            if im.mode not in ("RGB", "RGBA"):
                im = im.convert("RGB")
            im.save(out_tmp, format="WEBP", quality=int(quality), method=6)
        if out_tmp.is_file():
            data = out_tmp.read_bytes()
            if reg.is_webp_bytes(data):
                return data
    except Exception:
        return None
    return None


def encode_to_webp_bytes(
    input_path: Path,
    *,
    max_width: int = DEFAULT_WEBP_MAX_WIDTH,
    quality: int = DEFAULT_WEBP_QUALITY,
) -> bytes:
    """Convert any local raster image into validated compact WebP bytes (`<= max_width`, `<= 100 KB`)."""
    _validate_webp_params(max_width, quality)
    raw_in = input_path.read_bytes()
    if not raw_in:
        raise ValueError(f"Input image is empty: {input_path}")
    dims = ms.read_image_dimensions(raw_in)
    src_width = dims[0] if dims is not None else None

    # Allow clean already-WebP pass-through ONLY when strictly within width & byte budgets
    if reg.is_webp_bytes(raw_in):
        w_dims = reg.read_webp_dimensions(raw_in)
        if w_dims is not None and w_dims[0] <= max_width and len(raw_in) <= reg.MAX_LOCAL_THUMB_BYTES:
            return raw_in

    with tempfile.TemporaryDirectory(prefix="auctioneer-webp-") as td:
        out_tmp = Path(td) / "out.webp"
        for encoder in (
            lambda: _encode_via_ffmpeg(input_path, out_tmp, max_width=max_width, quality=quality),
            lambda: _encode_via_cwebp(input_path, out_tmp, max_width=max_width, quality=quality, src_width=src_width),
            lambda: _encode_via_pillow(input_path, out_tmp, max_width=max_width, quality=quality),
        ):
            if out_tmp.exists():
                out_tmp.unlink()
            encoded = encoder()
            if encoded is not None:
                _validate_encoded_webp(encoded, max_width=max_width)
                return encoded

    if reg.is_webp_bytes(raw_in):
        raise RuntimeError(
            "Input WebP exceeds width/size limits and no WebP encoder (ffmpeg/cwebp/Pillow) is available to resize it"
        )
    raise RuntimeError(
        "No WebP encoder available (checked ffmpeg, cwebp, Pillow) and input is not a compact WebP"
    )


def encode_local_webp_from_bytes(
    lot_id: str,
    raw_bytes: bytes,
    *,
    max_width: int = DEFAULT_WEBP_MAX_WIDTH,
    quality: int = DEFAULT_WEBP_QUALITY,
) -> bytes:
    """Validate raster magic bytes and encode `raw_bytes` into compact WebP bytes in memory."""
    if not reg.LOT_ID_RE.fullmatch(lot_id):
        raise ValueError(f"Invalid lot_id: {lot_id!r}")
    ext = ms.detect_image_ext(raw_bytes)
    if ext is None:
        raise ValueError(f"Payload for {lot_id} is not a valid raster image (jpg/png/webp/gif)")
    with tempfile.TemporaryDirectory(prefix="auctioneer-thumb-") as td:
        tmp_in = Path(td) / f"{lot_id}{ext}"
        tmp_in.write_bytes(raw_bytes)
        return encode_to_webp_bytes(tmp_in, max_width=max_width, quality=quality)


def encode_local_webp_from_source(
    lot_id: str,
    source: Path | str,
    *,
    max_width: int = DEFAULT_WEBP_MAX_WIDTH,
    quality: int = DEFAULT_WEBP_QUALITY,
) -> bytes:
    """Validate & encode a file path or `data:image/...;base64,...` string into compact WebP bytes."""
    if not reg.LOT_ID_RE.fullmatch(lot_id):
        raise ValueError(f"Invalid lot_id: {lot_id!r}")
    _validate_webp_params(max_width, quality)

    if isinstance(source, str) and source.strip().startswith("data:"):
        m = _DATA_URL_RE.match(source.strip())
        if not m:
            raise ValueError(f"Malformed image data URL for {lot_id}")
        subtype = m.group(1).lower()
        if subtype not in _ALLOWED_DATA_SUBTYPES:
            raise ValueError(
                f"Disallowed data URL image subtype `{subtype}` for {lot_id} "
                f"(allowed: {sorted(_ALLOWED_DATA_SUBTYPES)})"
            )
        try:
            raw_bytes = base64.b64decode(m.group(2), validate=True)
        except (binascii.Error, ValueError) as exc:
            raise ValueError(f"Invalid base64 image payload for {lot_id}: {exc}") from exc
        return encode_local_webp_from_bytes(lot_id, raw_bytes, max_width=max_width, quality=quality)

    in_path = Path(source)
    if not in_path.is_file():
        raise FileNotFoundError(f"Fallback image not found: {in_path}")
    raw_file = in_path.read_bytes()
    if ms.detect_image_ext(raw_file) is None:
        raise ValueError(f"Fallback file for {lot_id} is not a valid raster image: {in_path}")
    return encode_to_webp_bytes(in_path, max_width=max_width, quality=quality)


def _find_fallback_file(fallback_dir: Path | None, lot_id: str) -> Path | None:
    if fallback_dir is None or not fallback_dir.is_dir():
        return None
    for ext in (".webp", ".jpg", ".jpeg", ".png"):
        cand = fallback_dir / f"{lot_id}{ext}"
        if cand.is_file():
            return cand
    return None


# ---------------------------------------------------------------------------
# Two-phase atomic writes & deletions with byte-for-byte rollback
# ---------------------------------------------------------------------------

def _commit_planned_writes(
    planned_writes: dict[Path, bytes],
    planned_deletes: set[Path],
    repo_root: Path,
) -> set[str]:
    """Atomically apply planned file writes and deletions, rolling back everything on any error."""
    applied_writes: list[tuple[Path, bool, bytes | None]] = []
    applied_deletes: list[tuple[Path, bytes]] = []
    created_dirs: list[Path] = []
    modified_files: set[str] = set()

    try:
        for target_path, content_bytes in sorted(planned_writes.items(), key=lambda kv: kv[0].as_posix()):
            missing_parents: list[Path] = []
            cur = target_path.parent
            while not cur.exists():
                missing_parents.append(cur)
                if cur == cur.parent:
                    break
                cur = cur.parent
            if missing_parents:
                target_path.parent.mkdir(parents=True, exist_ok=True)
                created_dirs.extend(reversed(missing_parents))

            existed = target_path.exists()
            old_bytes = target_path.read_bytes() if existed else None
            if existed and old_bytes == content_bytes:
                continue
            applied_writes.append((target_path, existed, old_bytes))
            target_path.write_bytes(content_bytes)
            modified_files.add(target_path.relative_to(repo_root).as_posix())

        for del_path in sorted(planned_deletes, key=lambda p: p.as_posix()):
            if del_path in planned_writes or not del_path.is_file():
                continue
            old_bytes = del_path.read_bytes()
            applied_deletes.append((del_path, old_bytes))
            del_path.unlink()
            modified_files.add(del_path.relative_to(repo_root).as_posix())
    except BaseException:
        for d_path, old_bytes in reversed(applied_deletes):
            try:
                d_path.parent.mkdir(parents=True, exist_ok=True)
                with open(d_path, "wb") as df:
                    df.write(old_bytes)
            except OSError:
                pass
        for r_path, existed, old_bytes in reversed(applied_writes):
            try:
                if existed and old_bytes is not None:
                    with open(r_path, "wb") as rf:
                        rf.write(old_bytes)
                elif not existed and r_path.exists():
                    r_path.unlink()
            except OSError:
                pass
        for d in reversed(created_dirs):
            try:
                if d.exists() and not any(d.iterdir()):
                    d.rmdir()
            except OSError:
                pass
        raise

    return modified_files


# ---------------------------------------------------------------------------
# Batch resolution across registry lots (selection, planning, commit)
# ---------------------------------------------------------------------------

def _select_target_lots(
    lots: dict[str, dict[str, Any]],
    *,
    lot_ids: list[str] | None,
    line_filter: str | None,
    include_final: bool,
    active_only: bool,
    refresh: bool,
) -> list[dict[str, Any]]:
    if include_final and active_only:
        raise ValueError("Flags --include-final and --active-only are mutually exclusive")

    filter_set: set[str] | None = None
    if lot_ids is not None:
        filter_set = set(lot_ids)
        unknown = sorted(lid for lid in filter_set if lid not in lots)
        if unknown:
            raise ValueError(f"Unknown lot_id(s) not found in registry/lots/: {', '.join(unknown)}")

    selected: list[dict[str, Any]] = []
    for lid in sorted(lots.keys()):
        lot = lots[lid]
        if filter_set is not None and lid not in filter_set:
            continue
        if line_filter and lot.get("line") != line_filter:
            continue

        astate = str(lot.get("auction_state") or "upcoming")
        dec = str(lot.get("decision") or "new")
        if filter_set is not None:
            # Explicit --lots bypasses default sold/delisted/rejected filter unless --active-only is explicitly set
            if active_only and (astate in reg.FINAL_AUCTION_STATES or dec == "rejected"):
                continue
        else:
            if active_only and (astate in reg.FINAL_AUCTION_STATES or dec == "rejected"):
                continue
            if not active_only and not include_final and (astate in DEFAULT_SKIP_AUCTION_STATES or dec == "rejected"):
                continue

        media = lot.get("media") or {}
        if not refresh and media.get("thumb_url"):
            continue
        selected.append(lot)
    return selected


def _plan_card_render(
    planned_writes: dict[Path, bytes],
    renderer: reg.CardRenderer,
    repo_root: Path,
    lot_obj: dict[str, Any],
    vehicle_obj: dict[str, Any] | None,
    sibling_lots: list[dict[str, Any]],
) -> None:
    lpath = reg.lot_card_path(repo_root, str(lot_obj["line"]), str(lot_obj["lot_id"]))
    new_text = renderer.render_lot(lot_obj, vehicle_obj, sibling_lots=sibling_lots)
    new_bytes = new_text.encode("utf-8")
    old_bytes = lpath.read_bytes() if lpath.is_file() else None
    if new_bytes != old_bytes:
        planned_writes[lpath] = new_bytes


def _make_missing_entry(
    lot_obj: dict[str, Any],
    res: dict[str, Any],
    *,
    reason: str | None = None,
    preserved_existing: bool = False,
) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "lot_id": str(lot_obj["lot_id"]),
        "vin": str(lot_obj["vin"]).upper(),
        "line": lot_obj.get("line"),
        "auction_state": lot_obj.get("auction_state"),
        "decision": lot_obj.get("decision"),
        "url": lot_obj.get("url"),
        "status": res["status"],
        "reason": reason if reason is not None else res.get("reason"),
    }
    if preserved_existing:
        entry["preserved_existing"] = True
    return entry


def _attach_planned_local_webp(
    lot_obj: dict[str, Any],
    webp_bytes: bytes,
    *,
    repo_root: Path,
    now_iso: str,
    renderer: reg.CardRenderer,
    vehicle_obj: dict[str, Any] | None,
    sibling_lots: list[dict[str, Any]],
    planned_writes: dict[Path, bytes],
) -> str:
    lid = str(lot_obj["lot_id"])
    rel_ref = f"thumbs/{lid}.webp"
    wpath = repo_root / "docs" / rel_ref
    changed = reg.apply_lot_media(
        lot_obj,
        thumb_url=rel_ref,
        thumb_fallback_url=None,
        source="local_webp",
        resolved_at=now_iso,
    )
    old_w = wpath.read_bytes() if wpath.is_file() else None
    if webp_bytes != old_w:
        planned_writes[wpath] = webp_bytes
    if changed:
        _plan_card_render(planned_writes, renderer, repo_root, lot_obj, vehicle_obj, sibling_lots)
    return rel_ref


def _plan_local_fallback_for_lot(
    lot_obj: dict[str, Any],
    res: dict[str, Any],
    *,
    repo_root: Path,
    fallback_dir: Path | None,
    dl_fn: ms.BytesFetcherFn,
    now_iso: str,
    renderer: reg.CardRenderer,
    vehicle_obj: dict[str, Any] | None,
    sibling_lots: list[dict[str, Any]],
    planned_writes: dict[Path, bytes],
    fallback_local: list[dict[str, Any]],
    missing: list[dict[str, Any]],
) -> None:
    lid = str(lot_obj["lot_id"])
    vin = str(lot_obj["vin"]).upper()
    wpath = repo_root / "docs" / "thumbs" / f"{lid}.webp"
    fb_file = _find_fallback_file(fallback_dir, lid)
    existing_media = lot_obj.get("media") if isinstance(lot_obj.get("media"), dict) else {}
    had_external = isinstance(existing_media.get("thumb_url"), str) and existing_media["thumb_url"].startswith("https://")

    if had_external and fb_file is None and res.get("status") in _TRANSIENT_FAILURE_STATUSES:
        missing.append(_make_missing_entry(lot_obj, res, preserved_existing=True))
        return

    if fb_file is not None:
        try:
            webp_bytes = encode_local_webp_from_source(lid, fb_file)
            rel_ref = _attach_planned_local_webp(
                lot_obj, webp_bytes, repo_root=repo_root, now_iso=now_iso,
                renderer=renderer, vehicle_obj=vehicle_obj, sibling_lots=sibling_lots,
                planned_writes=planned_writes,
            )
            fallback_local.append({
                "lot_id": lid,
                "vin": vin,
                "thumb_url": rel_ref,
                "size_bytes": len(webp_bytes),
                "source_status": res["status"],
            })
        except Exception as exc:
            missing.append(_make_missing_entry(lot_obj, res, reason=f"Fallback file conversion failed: {exc}"))
        return

    if wpath.is_file():
        raw_existing = wpath.read_bytes()
        dims_existing = reg.read_webp_dimensions(raw_existing)
        if (
            reg.is_webp_bytes(raw_existing)
            and 0 < len(raw_existing) <= reg.MAX_LOCAL_THUMB_BYTES
            and dims_existing is not None
            and dims_existing[0] <= reg.MAX_LOCAL_THUMB_WIDTH
        ):
            rel_ref = f"thumbs/{lid}.webp"
            changed = reg.apply_lot_media(
                lot_obj,
                thumb_url=rel_ref,
                thumb_fallback_url=None,
                source="local_webp",
                resolved_at=now_iso,
                repo_root=repo_root,
                check_local_exists=True,
                check_local_webp=True,
            )
            if changed:
                _plan_card_render(planned_writes, renderer, repo_root, lot_obj, vehicle_obj, sibling_lots)
            fallback_local.append({
                "lot_id": lid,
                "vin": vin,
                "thumb_url": rel_ref,
                "size_bytes": len(raw_existing),
                "source_status": res["status"],
                "reused_existing_webp": True,
            })
            return

    if res.get("download_url"):
        try:
            raw_img = dl_fn(str(res["download_url"]))
            webp_bytes = encode_local_webp_from_bytes(lid, raw_img)
            rel_ref = _attach_planned_local_webp(
                lot_obj, webp_bytes, repo_root=repo_root, now_iso=now_iso,
                renderer=renderer, vehicle_obj=vehicle_obj, sibling_lots=sibling_lots,
                planned_writes=planned_writes,
            )
            fallback_local.append({
                "lot_id": lid,
                "vin": vin,
                "thumb_url": rel_ref,
                "size_bytes": len(webp_bytes),
                "source_status": res["status"],
                "downloaded_to_webp": True,
            })
        except Exception as exc:
            missing.append(_make_missing_entry(lot_obj, res, reason=f"Fallback download failed: {exc}"))
        return

    missing.append(_make_missing_entry(lot_obj, res))


def _has_external_thumb(lot_obj: dict[str, Any]) -> bool:
    media = lot_obj.get("media")
    return isinstance(media, dict) and isinstance(media.get("thumb_url"), str) and media["thumb_url"].startswith("https://")


def _retry_circuit_open_outcomes(
    outcomes: list[tuple[dict[str, Any], dict[str, Any]]],
    *,
    circuit_breaker: ms.HostCircuitBreaker,
    work_fn: Any,
    max_w: int,
) -> None:
    """After a cooldown pause, probe the first `circuit_open` lot and retry the rest if VinScan recovers."""
    retry_indices = [i for i, (_lot, res) in enumerate(outcomes) if res.get("status") == "circuit_open"]
    if not retry_indices:
        return

    remaining_indices = retry_indices
    if circuit_breaker.is_open("vinscan.ge"):
        if not circuit_breaker.can_probe("vinscan.ge"):
            return
        wait_s = circuit_breaker.remaining_cooldown("vinscan.ge")
        if wait_s > 0:
            time.sleep(wait_s)
        first_idx = retry_indices[0]
        outcomes[first_idx] = work_fn(outcomes[first_idx][0])
        if circuit_breaker.is_open("vinscan.ge"):
            return
        remaining_indices = retry_indices[1:]

    if not remaining_indices:
        return
    if max_w == 1 or len(remaining_indices) == 1:
        for idx in remaining_indices:
            outcomes[idx] = work_fn(outcomes[idx][0])
    else:
        with concurrent.futures.ThreadPoolExecutor(max_workers=min(max_w, len(remaining_indices))) as pool:
            retried = list(pool.map(work_fn, [outcomes[idx][0] for idx in remaining_indices]))
        for idx, pair in zip(remaining_indices, retried):
            outcomes[idx] = pair


def _run_resolve_workers(
    selected: list[dict[str, Any]],
    *,
    prefer_source: str,
    verify: bool,
    use_bid_rider_fallback: bool,
    workers: int,
    delay: float,
    timeout: float,
    circuit_threshold: int,
    circuit_cooldown: float | None,
    fetcher: ms.HtmlFetcherFn | None,
    bid_rider_fetcher: ms.HtmlFetcherFn | None,
    verifier: ms.UrlVerifierFn | None,
) -> list[tuple[dict[str, Any], dict[str, Any]]]:
    if not selected:
        return []
    eff_cooldown = (
        float(circuit_cooldown)
        if circuit_cooldown is not None
        else (ms.DEFAULT_CIRCUIT_COOLDOWN_SEC if delay > 0 else 0.05)
    )
    rate_limiter = ms.RateLimiter(delay)
    circuit_breaker = ms.HostCircuitBreaker(threshold=circuit_threshold, cooldown_sec=eff_cooldown)
    html_cache = ms.VinHtmlCache()
    raw_vs_fetch = fetcher or (lambda v: ms.default_fetch_vinscan_html(v, timeout=timeout))
    raw_br_fetch = bid_rider_fetcher or (lambda v: ms.default_fetch_bid_rider_html(v, timeout=timeout))

    def _cached_fetch(host: str, raw_fn: ms.HtmlFetcherFn) -> ms.HtmlFetcherFn:
        def _inner(vin: str) -> tuple[int, str]:
            def _rate_limited(v: str) -> tuple[int, str]:
                rate_limiter.wait()
                return raw_fn(v)

            return html_cache.get_or_fetch(host, vin, _rate_limited)

        return _inner

    vs_wrapped = _cached_fetch("vinscan.ge", raw_vs_fetch)
    br_wrapped = _cached_fetch("bid-rider.com", raw_br_fetch)

    def _work(lot_obj: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
        res = resolve_lot_thumb(
            str(lot_obj["lot_id"]),
            str(lot_obj["vin"]),
            prefer_source=prefer_source,
            verify=verify,
            use_bid_rider_fallback=use_bid_rider_fallback,
            timeout=timeout,
            fetcher=vs_wrapped,
            bid_rider_fetcher=br_wrapped,
            verifier=verifier,
            circuit_breaker=circuit_breaker,
            preserve_existing_external=_has_external_thumb(lot_obj),
        )
        return lot_obj, res

    max_w = max(1, min(int(workers), len(selected)))
    if max_w == 1:
        outcomes = [_work(lot_obj) for lot_obj in selected]
    else:
        with concurrent.futures.ThreadPoolExecutor(max_workers=max_w) as pool:
            outcomes = list(pool.map(_work, selected))

    _retry_circuit_open_outcomes(outcomes, circuit_breaker=circuit_breaker, work_fn=_work, max_w=max_w)
    return outcomes


def _plan_external_resolved_lot(
    lot_obj: dict[str, Any],
    res: dict[str, Any],
    *,
    repo_root: Path,
    now_iso: str,
    renderer: reg.CardRenderer,
    vehicle_obj: dict[str, Any] | None,
    sibling_lots: list[dict[str, Any]],
    planned_writes: dict[Path, bytes],
    planned_deletes: set[Path],
) -> dict[str, Any]:
    lid = str(lot_obj["lot_id"])
    wpath = repo_root / "docs" / "thumbs" / f"{lid}.webp"
    media_src = "bid_rider" if res.get("source") == "bid_rider" else "vinscan"
    changed = reg.apply_lot_media(
        lot_obj,
        thumb_url=res["thumb_url"],
        thumb_fallback_url=res.get("thumb_fallback_url"),
        source=media_src,
        resolved_at=now_iso,
    )
    if changed:
        _plan_card_render(planned_writes, renderer, repo_root, lot_obj, vehicle_obj, sibling_lots)
    if wpath.is_file():
        planned_deletes.add(wpath)
        return {**res, "removed_orphan_webp": True}
    return res


def _is_all_transient_failure(
    selected_count: int,
    resolved: list[dict[str, Any]],
    fallback_local: list[dict[str, Any]],
    missing: list[dict[str, Any]],
) -> bool:
    if selected_count <= 0 or resolved or fallback_local or not missing:
        return False
    return all(m.get("status") in _TRANSIENT_FAILURE_STATUSES for m in missing)


def resolve_registry_thumbs(
    repo_root: Path,
    *,
    lot_ids: list[str] | None = None,
    line_filter: str | None = None,
    include_final: bool = False,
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
    circuit_threshold: int = ms.DEFAULT_CIRCUIT_THRESHOLD,
    circuit_cooldown: float | None = None,
    fetcher: ms.HtmlFetcherFn | None = None,
    bid_rider_fetcher: ms.HtmlFetcherFn | None = None,
    verifier: ms.UrlVerifierFn | None = None,
    bytes_fetcher: ms.BytesFetcherFn | None = None,
) -> dict[str, Any]:
    if timeout <= 0:
        raise ValueError(f"timeout must be > 0, got {timeout!r}")
    if delay < 0:
        raise ValueError(f"delay must be >= 0, got {delay!r}")
    if workers < 1:
        raise ValueError(f"workers must be >= 1, got {workers!r}")

    vehicles = reg.load_all_vehicles(repo_root)
    lots = reg.load_all_lots(repo_root)
    lots_by_vin: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for lobj in lots.values():
        lots_by_vin[str(lobj["vin"]).upper()].append(lobj)

    selected = _select_target_lots(
        lots,
        lot_ids=lot_ids,
        line_filter=line_filter,
        include_final=include_final,
        active_only=active_only,
        refresh=refresh,
    )
    outcomes = _run_resolve_workers(
        selected,
        prefer_source=prefer_source,
        verify=verify,
        use_bid_rider_fallback=use_bid_rider_fallback,
        workers=workers,
        delay=delay,
        timeout=timeout,
        circuit_threshold=circuit_threshold,
        circuit_cooldown=circuit_cooldown,
        fetcher=fetcher,
        bid_rider_fetcher=bid_rider_fetcher,
        verifier=verifier,
    )

    now_iso = reg.utc_now_iso()
    renderer = reg.CardRenderer(repo_root)
    dl_fn = bytes_fetcher or (lambda u: ms.default_fetch_bytes(u, timeout=timeout))
    resolved: list[dict[str, Any]] = []
    fallback_local: list[dict[str, Any]] = []
    missing: list[dict[str, Any]] = []
    planned_writes: dict[Path, bytes] = {}
    planned_deletes: set[Path] = set()

    for lot_obj, res in outcomes:
        vin = str(lot_obj["vin"]).upper()
        if res["status"] == "ok" and res.get("thumb_url"):
            resolved.append(_plan_external_resolved_lot(
                lot_obj, res, repo_root=repo_root, now_iso=now_iso, renderer=renderer,
                vehicle_obj=vehicles.get(vin), sibling_lots=lots_by_vin.get(vin, []),
                planned_writes=planned_writes, planned_deletes=planned_deletes,
            ))
            continue

        _plan_local_fallback_for_lot(
            lot_obj, res, repo_root=repo_root, fallback_dir=fallback_dir, dl_fn=dl_fn,
            now_iso=now_iso, renderer=renderer, vehicle_obj=vehicles.get(vin),
            sibling_lots=lots_by_vin.get(vin, []), planned_writes=planned_writes,
            fallback_local=fallback_local, missing=missing,
        )

    modified_files = _commit_planned_writes(planned_writes, planned_deletes, repo_root) if (write and (planned_writes or planned_deletes)) else set()
    rep_status = "transient_error" if _is_all_transient_failure(len(selected), resolved, fallback_local, missing) else "ok"
    return {
        "status": rep_status,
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
    if fb_dir is not None and not fb_dir.is_dir():
        raise FileNotFoundError(f"Fallback directory not found: {fb_dir}")
    report = resolve_registry_thumbs(
        repo_root,
        lot_ids=lot_ids,
        line_filter=args.line,
        include_final=bool(args.include_final),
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
    return EXIT_TRANSIENT_FAIL if report["status"] == "transient_error" else EXIT_OK


def _collect_import_sources(args: argparse.Namespace) -> tuple[dict[str, Path | str], set[str]]:
    if bool(args.lot) != bool(args.image):
        raise ValueError("Flags --lot and --image must be provided together")

    sources: dict[str, Path | str] = {}
    explicit_lots: set[str] = set()
    if args.lot and args.image:
        lid = args.lot.strip()
        if not reg.LOT_ID_RE.fullmatch(lid):
            raise ValueError(f"Invalid --lot value: {lid!r}")
        sources[lid] = Path(args.image)
        explicit_lots.add(lid)

    if args.dir:
        src_dir = Path(args.dir)
        if not src_dir.is_dir():
            raise FileNotFoundError(f"Import directory not found: {src_dir}")
        for p in sorted(src_dir.iterdir()):
            if p.is_file() and p.suffix.lower() in (".webp", ".jpg", ".jpeg", ".png") and reg.LOT_ID_RE.fullmatch(p.stem):
                sources[p.stem] = p

    if args.manifest:
        raw_m = json.loads(Path(args.manifest).read_text(encoding="utf-8"))
        if not isinstance(raw_m, dict):
            raise ValueError("Manifest must be a JSON object mapping lot_id -> path or data URL")
        for lid, val in raw_m.items():
            lid_s = str(lid).strip()
            if not reg.LOT_ID_RE.fullmatch(lid_s):
                raise ValueError(f"Invalid lot_id in manifest: {lid!r}")
            if not isinstance(val, str) or not val.strip():
                raise ValueError(f"Manifest value for `{lid_s}` must be a non-empty string path or data URL")
            sources[lid_s] = val.strip()

    if not sources:
        raise ValueError("No fallback images specified (use --lot/--image, --dir, or --manifest)")
    return sources, explicit_lots


def cmd_import_webp(args: argparse.Namespace) -> int:
    _validate_webp_params(int(args.max_width), int(args.quality))
    repo_root = Path(args.repo_root).resolve()
    sources, explicit_lots = _collect_import_sources(args)

    vehicles = reg.load_all_vehicles(repo_root)
    lots = reg.load_all_lots(repo_root)
    missing_explicit = sorted(lid for lid in explicit_lots if lid not in lots)
    if missing_explicit:
        raise ValueError(f"Lot(s) not found in registry/lots/: {', '.join(missing_explicit)}")

    lots_by_vin: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for lobj in lots.values():
        lots_by_vin[str(lobj["vin"]).upper()].append(lobj)

    now_iso = reg.utc_now_iso()
    renderer = reg.CardRenderer(repo_root)
    imported: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    planned_writes: dict[Path, bytes] = {}

    # Phase 1: Validate & encode ALL images in memory before writing anything to disk
    for lid, src in sorted(sources.items()):
        if lid not in lots:
            skipped.append({"lot_id": lid, "reason": "not found in registry/lots/"})
            continue
        lot_obj = lots[lid]
        vin = str(lot_obj["vin"]).upper()
        rel_ref = f"thumbs/{lid}.webp"
        wpath = repo_root / "docs" / rel_ref

        webp_bytes = encode_local_webp_from_source(
            lid,
            src,
            max_width=int(args.max_width),
            quality=int(args.quality),
        )
        changed = reg.apply_lot_media(
            lot_obj,
            thumb_url=rel_ref,
            thumb_fallback_url=None,
            source="local_webp",
            resolved_at=now_iso,
        )
        old_w = wpath.read_bytes() if wpath.is_file() else None
        if webp_bytes != old_w:
            planned_writes[wpath] = webp_bytes
        if changed:
            _plan_card_render(planned_writes, renderer, repo_root, lot_obj, vehicles.get(vin), lots_by_vin.get(vin, []))
        imported.append({"lot_id": lid, "thumb_url": rel_ref, "size_bytes": len(webp_bytes)})

    # Phase 2: Atomic commit with rollback (only when --write)
    modified_files: set[str] = set()
    if args.write and planned_writes:
        modified_files = _commit_planned_writes(planned_writes, set(), repo_root)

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
    expired_urls: list[dict[str, Any]] = []
    referenced_local: set[str] = set()
    counts = {"total_lots": len(lots), "external": 0, "local_webp": 0, "missing": 0}

    for lid, lot in sorted(lots.items()):
        rel = lot.get("_path", lid)
        lst = lot.get("listing") or {}
        for legacy_k in ("thumb_url", "thumb_fallback_url"):
            if legacy_k in lst:
                errors.append(f"{rel}: forbidden legacy listing.{legacy_k} (must live in lot.media)")

        media = lot.get("media")
        for merr in reg.validate_lot_media(
            media,
            lot_id=lid,
            repo_root=repo_root,
            check_local_exists=True,
            check_local_webp=True,
        ):
            errors.append(f"{rel}: {merr}")

        m_dict = media if isinstance(media, dict) else {}
        tu = m_dict.get("thumb_url")
        tf = m_dict.get("thumb_fallback_url")
        if not tu:
            counts["missing"] += 1
        elif isinstance(tu, str) and tu.startswith("thumbs/"):
            counts["local_webp"] += 1
            referenced_local.add(tu)
        else:
            counts["external"] += 1
        if isinstance(tf, str) and tf.startswith("thumbs/"):
            referenced_local.add(tf)

        if args.online and isinstance(tu, str) and tu.startswith("https://"):
            astate = str(lot.get("auction_state") or "upcoming")
            dec = str(lot.get("decision") or "new")
            if args.line and lot.get("line") != args.line:
                continue
            if not args.include_final and (astate in DEFAULT_SKIP_AUCTION_STATES or dec == "rejected"):
                continue
            if not ms.default_verify_image_url(tu, timeout=float(args.timeout)):
                fb_ok = bool(tf and isinstance(tf, str) and tf.startswith("https://") and ms.default_verify_image_url(tf, timeout=float(args.timeout)))
                expired_urls.append({
                    "lot_id": lid,
                    "thumb_url": tu,
                    "fallback_available": fb_ok,
                })
                warnings.append(f"{rel}: external media.thumb_url unavailable online (fallback_available={fb_ok})")

    dir_errors, dir_warnings = reg.audit_local_thumbs_dir(repo_root, referenced_local, check_webp_bytes=True)
    errors.extend(dir_errors)
    warnings.extend(dir_warnings)

    out: dict[str, Any] = {
        "status": "ok" if not errors else "failed",
        "counts": counts,
        "errors_count": len(errors),
        "warnings_count": len(warnings),
        "errors": errors,
        "warnings": warnings,
    }
    if args.online:
        out["expired_urls"] = expired_urls
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return EXIT_OK if not errors else EXIT_AUDIT_FAIL


def cmd_prune_orphans(args: argparse.Namespace) -> int:
    repo_root = Path(args.repo_root).resolve()
    lots = reg.load_all_lots(repo_root)
    referenced_local: set[str] = set()
    for lot in lots.values():
        media = lot.get("media")
        if not isinstance(media, dict):
            continue
        for fld in ("thumb_url", "thumb_fallback_url"):
            val = media.get(fld)
            if isinstance(val, str) and val.startswith("thumbs/"):
                referenced_local.add(val)

    orphans: list[str] = []
    planned_deletes: set[Path] = set()
    thumbs_dir = repo_root / "docs" / "thumbs"
    if thumbs_dir.exists():
        for p in sorted(thumbs_dir.iterdir()):
            if not p.is_file() or not reg.LOCAL_THUMB_FILE_RE.fullmatch(p.name):
                continue
            if f"thumbs/{p.name}" not in referenced_local:
                orphans.append(f"docs/thumbs/{p.name}")
                planned_deletes.add(p)

    modified_files: set[str] = set()
    if args.write and planned_deletes:
        modified_files = _commit_planned_writes({}, planned_deletes, repo_root)

    report = {
        "status": "ok",
        "written": bool(args.write),
        "orphans_count": len(orphans),
        "orphans": orphans,
        "modified_files": sorted(modified_files),
        "commit_subject": f"Thumbs prune-orphans: {len(orphans)} removed",
        "commit_body": f"Removed orphan local thumbnails: {len(orphans)}",
    }
    payload = json.dumps(report, ensure_ascii=False, indent=2) + "\n"
    if args.out:
        out_p = Path(args.out)
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(payload, encoding="utf-8", newline="\n")
    print(payload, end="")
    return EXIT_OK


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Auctioneer thumbnail Single Writer CLI (VinScan.ge / Bid Rider + local WebP).")
    p.add_argument("--repo-root", default=str(REPO_ROOT_DEFAULT), help="Path to auctioneer repo root")
    sub = p.add_subparsers(dest="command", required=True)

    sp_res = sub.add_parser("resolve", help="Resolve missing lot thumbnails via VinScan.ge / Bid Rider SSR")
    sp_res.add_argument("--lots", default=None, help="Comma/space-separated lot_ids (bypasses default sold/delisted/rejected filter)")
    sp_res.add_argument("--line", default=None, help="Filter by vehicle line")
    sp_res.add_argument("--include-final", action="store_true", help="Also include sold, delisted, and rejected lots")
    sp_res.add_argument("--active-only", action="store_true", help="Strictly active non-final lots (also skips won)")
    sp_res.add_argument("--refresh", action="store_true", help="Re-resolve lots that already have thumb_url")
    sp_res.add_argument("--prefer", choices=("upstream", "vinscan"), default="upstream", help="Primary URL preference")
    sp_res.add_argument("--no-verify", action="store_true", help="Skip HTTP image verification of resolved URLs")
    sp_res.add_argument("--workers", type=int, default=DEFAULT_WORKERS, help="Parallel HTTP workers (default: 2)")
    sp_res.add_argument("--delay", type=float, default=DEFAULT_DELAY_SEC, help="Minimum global delay between requests in seconds (default: 0.25)")
    sp_res.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT_SEC, help="HTTP timeout in seconds")
    sp_res.add_argument("--fallback-dir", default=None, help="Directory with fallback <lot_id>.(jpg|png|webp) files")
    sp_res.add_argument("--write", action="store_true", help="Persist resolved lot.media into registry/lots/ (and local WebP if needed)")
    sp_res.add_argument("--out", default=None, help="Optional JSON report output path (consumable by git_sync.py publish --zone core --from-report)")
    sp_res.set_defaults(func=cmd_resolve)

    sp_imp = sub.add_parser("import-webp", help="Convert local fallback image(s) to docs/thumbs/<lot_id>.webp")
    sp_imp.add_argument("--lot", default=None, help="Single lot_id (must be paired with --image)")
    sp_imp.add_argument("--image", default=None, help="Path to source image for --lot")
    sp_imp.add_argument("--dir", default=None, help="Directory of <lot_id>.(jpg|jpeg|png|webp) files")
    sp_imp.add_argument("--manifest", default=None, help="JSON file mapping lot_id -> image path or data URL")
    sp_imp.add_argument("--max-width", type=int, default=DEFAULT_WEBP_MAX_WIDTH, help=f"Max WebP width in px (16..{reg.MAX_LOCAL_THUMB_WIDTH})")
    sp_imp.add_argument("--quality", type=int, default=DEFAULT_WEBP_QUALITY)
    sp_imp.add_argument("--write", action="store_true", help="Write WebP files to docs/thumbs/ and update registry/lots/")
    sp_imp.add_argument("--out", default=None, help="Optional JSON report output path (consumable by git_sync.py publish --zone core --from-report)")
    sp_imp.set_defaults(func=cmd_import_webp)

    sp_aud = sub.add_parser("audit", help="Validate lot.media and docs/thumbs/ across registry/lots/")
    sp_aud.add_argument("--online", action="store_true", help="Probe external thumb_url availability via HTTP (off by default for CI)")
    sp_aud.add_argument("--line", default=None, help="Filter online check by vehicle line")
    sp_aud.add_argument("--include-final", action="store_true", help="Include sold/delisted/rejected lots in --online check")
    sp_aud.add_argument("--timeout", type=float, default=10.0, help="HTTP timeout for --online probe")
    sp_aud.set_defaults(func=cmd_audit)

    sp_pr = sub.add_parser("prune-orphans", help="Remove unreferenced docs/thumbs/<lot_id>.webp files")
    sp_pr.add_argument("--write", action="store_true", help="Delete orphan WebP files from docs/thumbs/")
    sp_pr.add_argument("--out", default=None, help="Optional JSON report output path (consumable by git_sync.py publish --zone core --from-report)")
    sp_pr.set_defaults(func=cmd_prune_orphans)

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
