"""Dual-engine PNG coordinate grid, zoom-crop, click crosshair, dHash, and ROI diff.

Uses Pillow (PIL) for fast decoding/rendering/compositing (~15-35ms on 1280x720) when available,
and falls back automatically to pure-Python stdlib (pass `use_pil=False` to force fallback).
"""
from __future__ import annotations

import base64
import io
import struct
import zlib
from typing import Any

try:
    from PIL import Image, ImageChops, ImageDraw, ImageFont

    _HAS_PIL = True
except Exception:
    Image = None  # type: ignore[assignment]
    ImageChops = None  # type: ignore[assignment]
    ImageDraw = None  # type: ignore[assignment]
    ImageFont = None  # type: ignore[assignment]
    _HAS_PIL = False

_PNG_SIG = b"\x89PNG\r\n\x1a\n"

# Compact 3x5 bitmap font for coordinate ruler labels (digits + 'x').
_FONT_3X5: dict[str, tuple[str, ...]] = {
    "0": ("111", "101", "101", "101", "111"),
    "1": ("010", "110", "010", "010", "111"),
    "2": ("111", "001", "111", "100", "111"),
    "3": ("111", "001", "111", "001", "111"),
    "4": ("101", "101", "111", "001", "001"),
    "5": ("111", "100", "111", "001", "111"),
    "6": ("111", "100", "111", "101", "111"),
    "7": ("111", "001", "001", "010", "010"),
    "8": ("111", "101", "111", "101", "111"),
    "9": ("111", "101", "111", "001", "111"),
    "x": ("101", "101", "010", "101", "101"),
}

THUMB_W = 64
THUMB_H = 36
ROI_RADIUS = 80
TILE_COLS = 16
TILE_ROWS = 9
HISTORY_MAX = 5


def _should_use_pil(use_pil: bool | None) -> bool:
    if use_pil is None:
        return _HAS_PIL
    return bool(use_pil and _HAS_PIL)


def _paeth(a: int, b: int, c: int) -> int:
    p = a + b - c
    pa = abs(p - a)
    pb = abs(p - b)
    pc = abs(p - c)
    if pa <= pb and pa <= pc:
        return a
    if pb <= pc:
        return b
    return c


def _unfilter_scanlines(raw_data: bytes, w: int, h: int, bpp: int) -> bytearray | None:
    stride = w * bpp
    expected = h * (stride + 1)
    if len(raw_data) < expected:
        return None
    out = bytearray(h * stride)
    prev_row = bytearray(stride)
    pos = 0
    for y in range(h):
        ftype = raw_data[pos]
        pos += 1
        row = bytearray(raw_data[pos : pos + stride])
        pos += stride
        if ftype == 1:  # Sub
            for i in range(bpp, stride):
                row[i] = (row[i] + row[i - bpp]) & 0xFF
        elif ftype == 2:  # Up
            for i in range(stride):
                row[i] = (row[i] + prev_row[i]) & 0xFF
        elif ftype == 3:  # Average
            for i in range(stride):
                left = row[i - bpp] if i >= bpp else 0
                row[i] = (row[i] + ((left + prev_row[i]) >> 1)) & 0xFF
        elif ftype == 4:  # Paeth
            for i in range(stride):
                left = row[i - bpp] if i >= bpp else 0
                up = prev_row[i]
                up_left = prev_row[i - bpp] if i >= bpp else 0
                row[i] = (row[i] + _paeth(left, up, up_left)) & 0xFF
        elif ftype != 0:
            return None
        dst = y * stride
        out[dst : dst + stride] = row
        prev_row = row
    return out


def _decode_png_rgb(raw_bytes: bytes, *, use_pil: bool | None = None) -> tuple[int, int, bytearray] | None:
    """Decode non-interlaced 8-bit PNG (or any PNG when Pillow is active) to tightly packed RGB bytearray."""
    if not raw_bytes.startswith(_PNG_SIG):
        return None
    if _should_use_pil(use_pil):
        try:
            with Image.open(io.BytesIO(raw_bytes)) as im:
                if im.mode != "RGB":
                    im = im.convert("RGB")
                w, h = im.size
                if w <= 0 or h <= 0 or w * h > 4_000_000:
                    return None
                return w, h, bytearray(im.tobytes())
        except Exception:
            return None

    pos = 8
    n = len(raw_bytes)
    w = h = bit_depth = color_type = interlace = 0
    idat_parts: list[bytes] = []
    palette: bytes = b""
    while pos + 8 <= n:
        length, ctype = struct.unpack(">I4s", raw_bytes[pos : pos + 8])
        pos += 8
        if pos + length + 4 > n:
            return None
        chunk = raw_bytes[pos : pos + length]
        pos += length + 4  # skip CRC
        if ctype == b"IHDR":
            if length != 13:
                return None
            w, h, bit_depth, color_type, comp, flt, interlace = struct.unpack(">IIBBBBB", chunk)
            if bit_depth != 8 or comp != 0 or flt != 0 or interlace != 0:
                return None
            if w <= 0 or h <= 0 or w * h > 4_000_000:
                return None
        elif ctype == b"PLTE":
            palette = chunk
        elif ctype == b"IDAT":
            idat_parts.append(chunk)
        elif ctype == b"IEND":
            break
    if not w or not h or not idat_parts:
        return None
    try:
        inflated = zlib.decompress(b"".join(idat_parts))
    except zlib.error:
        return None

    bpp_map = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}
    bpp = bpp_map.get(color_type)
    if bpp is None:
        return None
    raw_px = _unfilter_scanlines(inflated, w, h, bpp)
    if raw_px is None:
        return None

    if color_type == 2:
        return w, h, raw_px
    rgb = bytearray(w * h * 3)
    if color_type == 6:  # RGBA -> RGB
        rgb[0::3] = raw_px[0::4]
        rgb[1::3] = raw_px[1::4]
        rgb[2::3] = raw_px[2::4]
        return w, h, rgb
    if color_type == 0:  # Gray
        rgb[0::3] = raw_px
        rgb[1::3] = raw_px
        rgb[2::3] = raw_px
        return w, h, rgb
    if color_type == 4:  # Gray + Alpha
        g = raw_px[0::2]
        rgb[0::3] = g
        rgb[1::3] = g
        rgb[2::3] = g
        return w, h, rgb
    if color_type == 3 and palette:  # Indexed palette
        pal_count = len(palette) // 3
        j = 0
        for idx in raw_px:
            pi = (idx if idx < pal_count else 0) * 3
            rgb[j] = palette[pi]
            rgb[j + 1] = palette[pi + 1]
            rgb[j + 2] = palette[pi + 2]
            j += 3
        return w, h, rgb
    return None


def _encode_png_rgb(w: int, h: int, rgb: bytearray | bytes, *, level: int = 1) -> bytes:
    stride = w * 3
    raw = bytearray(h * (stride + 1))
    mv = memoryview(rgb)
    for y in range(h):
        dst = y * (stride + 1)
        raw[dst] = 0
        src = y * stride
        raw[dst + 1 : dst + 1 + stride] = mv[src : src + stride]
    compressed = zlib.compress(raw, level=level)

    def _chunk(ctype: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(ctype)
        crc = zlib.crc32(data, crc) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + ctype + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)
    return _PNG_SIG + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", compressed) + _chunk(b"IEND", b"")


def _compute_thumb(w: int, h: int, rgb: bytearray | bytes, tw: int = THUMB_W, th: int = THUMB_H) -> bytes:
    """Sample an average-pooled tw x th RGB thumbnail for fast frame-diff computation."""
    out = bytearray(tw * th * 3)
    stride = w * 3
    j = 0
    for ty in range(th):
        y0 = (ty * h) // th
        y1 = max(y0 + 1, ((ty + 1) * h) // th)
        ys = (y0, (y0 + y1) // 2, y1 - 1) if (y1 - y0) >= 3 else (y0,)
        for tx in range(tw):
            x0 = (tx * w) // tw
            x1 = max(x0 + 1, ((tx + 1) * w) // tw)
            xs = (x0, (x0 + x1) // 2, x1 - 1) if (x1 - x0) >= 3 else (x0,)
            sr = sg = sb = cnt = 0
            for y in ys:
                roff = y * stride
                for x in xs:
                    p = roff + x * 3
                    sr += rgb[p]
                    sg += rgb[p + 1]
                    sb += rgb[p + 2]
                    cnt += 1
            out[j] = sr // cnt
            out[j + 1] = sg // cnt
            out[j + 2] = sb // cnt
            j += 3
    return bytes(out)


def _compute_thumb_pil(im: Any, tw: int = THUMB_W, th: int = THUMB_H) -> bytes:
    thumb_im = im.resize((tw, th), Image.BILINEAR)
    if thumb_im.mode != "RGB":
        thumb_im = thumb_im.convert("RGB")
    return thumb_im.tobytes()


def compute_dhash64(thumb: bytes | None, tw: int = THUMB_W, th: int = THUMB_H) -> int | None:
    """Compute a 64-bit difference hash (9x8 grayscale comparison) from an RGB thumbnail."""
    if not thumb or len(thumb) != tw * th * 3:
        return None
    gw, gh = 9, 8
    gray = [0] * (gw * gh)
    row_stride = tw * 3
    for gy in range(gh):
        sy = min(th - 1, (gy * th) // gh)
        off = sy * row_stride
        for gx in range(gw):
            sx = min(tw - 1, (gx * tw) // gw)
            p = off + sx * 3
            # Fast integer luma approximation
            gray[gy * gw + gx] = (thumb[p] * 299 + thumb[p + 1] * 587 + thumb[p + 2] * 114) // 1000
    hval = 0
    bit = 0
    for gy in range(gh):
        row = gy * gw
        for gx in range(gw - 1):
            if gray[row + gx] > gray[row + gx + 1]:
                hval |= 1 << bit
            bit += 1
    return hval


def hamming_distance(a: int | None, b: int | None) -> int | None:
    """Return Hamming distance between two 64-bit integers."""
    if a is None or b is None:
        return None
    return (int(a) ^ int(b)).bit_count()


def compute_frame_diff_pct(prev_thumb: bytes | None, cur_thumb: bytes | None, *, threshold: int = 12) -> float | None:
    """Return percentage (0..100) of sampled thumbnail cells whose mean RGB delta exceeds threshold."""
    if not prev_thumb or not cur_thumb or len(prev_thumb) != len(cur_thumb):
        return None
    cells = len(prev_thumb) // 3
    if cells == 0:
        return None
    changed = 0
    thresh3 = threshold * 3
    for i in range(0, len(prev_thumb), 3):
        dr = abs(prev_thumb[i] - cur_thumb[i])
        dg = abs(prev_thumb[i + 1] - cur_thumb[i + 1])
        db = abs(prev_thumb[i + 2] - cur_thumb[i + 2])
        if (dr + dg + db) >= thresh3:
            changed += 1
    return round(100.0 * changed / cells, 2)


def _blend_px(rgb: bytearray, stride: int, w: int, h: int, x: int, y: int, r: int, g: int, b: int, alpha_num: int, alpha_den: int = 10) -> None:
    if 0 <= x < w and 0 <= y < h:
        p = y * stride + x * 3
        inv = alpha_den - alpha_num
        rgb[p] = (rgb[p] * inv + r * alpha_num) // alpha_den
        rgb[p + 1] = (rgb[p + 1] * inv + g * alpha_num) // alpha_den
        rgb[p + 2] = (rgb[p + 2] * inv + b * alpha_num) // alpha_den


def _draw_rect_dark(rgb: bytearray, stride: int, w: int, h: int, x0: int, y0: int, x1: int, y1: int) -> None:
    x0 = max(0, x0)
    y0 = max(0, y0)
    x1 = min(w, x1)
    y1 = min(h, y1)
    for y in range(y0, y1):
        roff = y * stride
        for x in range(x0, x1):
            p = roff + x * 3
            rgb[p] = rgb[p] // 3
            rgb[p + 1] = rgb[p + 1] // 3
            rgb[p + 2] = rgb[p + 2] // 3


def _draw_label(rgb: bytearray, stride: int, w: int, h: int, x: int, y: int, text: str, scale: int = 1) -> None:
    """Compact stdlib bitmap label (scale=1 by default to avoid covering edge text/taskbar icons)."""
    tw = len(text) * 4 * scale + 1
    th = 5 * scale + 2
    _draw_rect_dark(rgb, stride, w, h, x - 1, y - 1, x + tw, y + th)
    cx = x
    for ch in text:
        glyph = _FONT_3X5.get(ch)
        if not glyph:
            cx += 4 * scale
            continue
        for gy, row in enumerate(glyph):
            for gx, bit in enumerate(row):
                if bit == "1":
                    for sy in range(scale):
                        py = y + gy * scale + sy
                        if 0 <= py < h:
                            roff = py * stride
                            for sx in range(scale):
                                px = cx + gx * scale + sx
                                if 0 <= px < w:
                                    p = roff + px * 3
                                    rgb[p] = 255
                                    rgb[p + 1] = 235
                                    rgb[p + 2] = 0
        cx += 4 * scale


def _extract_roi_bytes(
    w: int,
    h: int,
    rgb: bytearray | bytes,
    click_xy: tuple[int, int],
    radius: int = ROI_RADIUS,
) -> tuple[int, int, int, int, bytes] | None:
    cx, cy = int(click_xy[0]), int(click_xy[1])
    if w <= 0 or h <= 0 or radius <= 0 or not (0 <= cx < w and 0 <= cy < h):
        return None
    x0 = max(0, cx - radius)
    y0 = max(0, cy - radius)
    x1 = min(w, cx + radius)
    y1 = min(h, cy + radius)
    if x1 <= x0 or y1 <= y0:
        return None
    stride = w * 3
    row_len = (x1 - x0) * 3
    out = bytearray((y1 - y0) * row_len)
    mv = memoryview(rgb)
    dst = 0
    for y in range(y0, y1):
        src = y * stride + x0 * 3
        out[dst : dst + row_len] = mv[src : src + row_len]
        dst += row_len
    return x0, y0, x1, y1, bytes(out)


def compute_roi_stats(
    prev_roi: tuple[int, int, int, int, bytes] | bytes | None,
    cur_roi: tuple[int, int, int, int, bytes] | bytes | None,
    *,
    threshold: int = 12,
    use_pil: bool | None = None,
) -> tuple[float | None, float | None]:
    """Return (diff_pct 0..100, mean_l1 0..255) for an ROI pair."""
    if not prev_roi or not cur_roi:
        return None, None
    if isinstance(prev_roi, tuple) and isinstance(cur_roi, tuple):
        if prev_roi[:4] != cur_roi[:4]:
            return None, None
        x0, y0, x1, y1, b_prev = prev_roi
        b_cur = cur_roi[4]
        rw, rh = x1 - x0, y1 - y0
    else:
        b_prev, b_cur = prev_roi, cur_roi
        rw = rh = 0
    if not isinstance(b_prev, (bytes, bytearray)) or not isinstance(b_cur, (bytes, bytearray)):
        return None, None
    n = len(b_prev)
    if n == 0 or n != len(b_cur) or n % 3 != 0:
        return None, None

    if _should_use_pil(use_pil) and rw > 0 and rh > 0 and rw * rh * 3 == n:
        try:
            im1 = Image.frombytes("RGB", (rw, rh), bytes(b_prev))
            im2 = Image.frombytes("RGB", (rw, rh), bytes(b_cur))
            diff = ImageChops.difference(im1, im2).convert("L")
            hist = diff.histogram()
            total_px = rw * rh
            sum_l1 = sum(val * cnt for val, cnt in enumerate(hist))
            changed = sum(hist[threshold:])
            return round(100.0 * changed / total_px, 2), round(sum_l1 / float(total_px), 3)
        except Exception:
            pass

    total_px = n // 3
    byte_step = 3 if total_px <= 6400 else 6
    thresh3 = threshold * 3
    changed = 0
    sampled = 0
    sum_l1 = 0
    for i in range(0, n, byte_step):
        dr = abs(b_prev[i] - b_cur[i])
        dg = abs(b_prev[i + 1] - b_cur[i + 1])
        db = abs(b_prev[i + 2] - b_cur[i + 2])
        s = dr + dg + db
        sum_l1 += s
        if s >= thresh3:
            changed += 1
        sampled += 1
    if not sampled:
        return None, None
    return round(100.0 * changed / sampled, 2), round(sum_l1 / (sampled * 3.0), 3)


def compute_roi_diff_pct(
    prev_roi: tuple[int, int, int, int, bytes] | bytes | None,
    cur_roi: tuple[int, int, int, int, bytes] | bytes | None,
    *,
    threshold: int = 12,
    use_pil: bool | None = None,
) -> float | None:
    """Return percentage (0..100) of ROI pixels whose mean RGB delta exceeds threshold."""
    pct, _ = compute_roi_stats(prev_roi, cur_roi, threshold=threshold, use_pil=use_pil)
    return pct


def _thumb_mean_l1(a: bytes, b: bytes) -> float:
    n = len(a)
    if n == 0 or n != len(b):
        return 255.0
    total = 0
    for i in range(0, n, 3):
        dr = a[i] - b[i]
        dg = a[i + 1] - b[i + 1]
        db = a[i + 2] - b[i + 2]
        total += (dr if dr >= 0 else -dr) + (dg if dg >= 0 else -dg) + (db if db >= 0 else -db)
    return total / float(n)


def _compute_scroll_shift(
    prev_thumb: bytes,
    cur_thumb: bytes,
    tw: int = THUMB_W,
    th: int = THUMB_H,
    max_shift: int = 18,
    min_shift: int = 2,
) -> dict[str, float | int]:
    """Estimate vertical scroll shift (rows) by comparing shifted thumbnail overlap."""
    row_stride = tw * 3
    col_offs = range(0, row_stride, 6)
    unshifted_sum = 0
    unshifted_cnt = 0
    for y in range(th):
        off = y * row_stride
        for c in col_offs:
            p = off + c
            dr = prev_thumb[p] - cur_thumb[p]
            dg = prev_thumb[p + 1] - cur_thumb[p + 1]
            db = prev_thumb[p + 2] - cur_thumb[p + 2]
            unshifted_sum += (dr if dr >= 0 else -dr) + (dg if dg >= 0 else -dg) + (db if db >= 0 else -db)
            unshifted_cnt += 3
    base_l1 = unshifted_sum / float(unshifted_cnt) if unshifted_cnt else 0.0
    best_shift = 0
    best_l1 = base_l1
    hi = min(max_shift, th - 6)
    for dy in range(-hi, hi + 1):
        if -min_shift < dy < min_shift:
            continue
        y_start = max(0, -dy)
        y_end = min(th, th - dy)
        if y_end - y_start < 10:
            continue
        s = 0
        cnt = 0
        for y in range(y_start, y_end, 2):
            p_off = y * row_stride
            c_off = (y + dy) * row_stride
            for c in col_offs:
                pi = p_off + c
                ci = c_off + c
                dr = prev_thumb[pi] - cur_thumb[ci]
                dg = prev_thumb[pi + 1] - cur_thumb[ci + 1]
                db = prev_thumb[pi + 2] - cur_thumb[ci + 2]
                s += (dr if dr >= 0 else -dr) + (dg if dg >= 0 else -dg) + (db if db >= 0 else -db)
                cnt += 3
        if cnt:
            l1 = s / float(cnt)
            if l1 < best_l1:
                best_l1 = l1
                best_shift = dy
    gain = max(0.0, base_l1 - best_l1)
    return {"best_shift": best_shift, "shift_gain": round(gain, 2)}


def compute_screen_metrics(
    prev_thumb: bytes | None,
    cur_thumb: bytes | None,
    *,
    thumb_history: list[bytes] | None = None,
    roi_diff_pct: float | None = None,
    roi_l1: float | None = None,
    roi_changed_frac_full: float | None = None,
    roi_l1_full: float | None = None,
    action_kind: str = "click",
    tw: int = THUMB_W,
    th: int = THUMB_H,
    tile_cols: int = TILE_COLS,
    tile_rows: int = TILE_ROWS,
    tile_noise_l1: float = 6.0,
) -> dict[str, Any]:
    """Compute spatial tile, full-res ROI, dHash64, scroll-shift, and history metrics."""
    effective_roi_frac = roi_changed_frac_full
    if effective_roi_frac is None and roi_diff_pct is not None:
        effective_roi_frac = round(roi_diff_pct / 100.0, 4)
    effective_roi_l1 = roi_l1_full if roi_l1_full is not None else roi_l1

    cur_dhash = compute_dhash64(cur_thumb, tw=tw, th=th)
    prev_dhash = compute_dhash64(prev_thumb, tw=tw, th=th)
    dhash_dist = hamming_distance(prev_dhash, cur_dhash)

    metrics: dict[str, Any] = {
        "mean_l1": None,
        "diff_pct": None,
        "changed_tiles": 0,
        "changed_rows": 0,
        "changed_cols": 0,
        "roi_l1": round(effective_roi_l1, 3) if effective_roi_l1 is not None else None,
        "roi_active_frac": effective_roi_frac,
        "roi_l1_full": round(effective_roi_l1, 3) if effective_roi_l1 is not None else None,
        "roi_changed_frac_full": effective_roi_frac,
        "dhash64": f"{cur_dhash:016x}" if cur_dhash is not None else None,
        "dhash_dist": dhash_dist,
        "scroll_shift": None,
        "history_min_l1": None,
        "history_match_age": None,
    }
    if not cur_thumb or len(cur_thumb) != tw * th * 3:
        return metrics

    if prev_thumb and len(prev_thumb) == len(cur_thumb):
        metrics["mean_l1"] = round(_thumb_mean_l1(prev_thumb, cur_thumb), 3)
        metrics["diff_pct"] = compute_frame_diff_pct(prev_thumb, cur_thumb)
        tile_w = max(1, tw // tile_cols)
        tile_h = max(1, th // tile_rows)
        changed_tiles = 0
        row_hits: set[int] = set()
        col_hits: set[int] = set()
        row_stride = tw * 3
        for tr in range(tile_rows):
            y0 = tr * tile_h
            y1 = min(th, y0 + tile_h)
            for tc in range(tile_cols):
                x0 = tc * tile_w
                x1 = min(tw, x0 + tile_w)
                tsum = 0
                tcnt = 0
                for y in range(y0, y1):
                    roff = y * row_stride
                    for x in range(x0, x1):
                        p = roff + x * 3
                        dr = prev_thumb[p] - cur_thumb[p]
                        dg = prev_thumb[p + 1] - cur_thumb[p + 1]
                        db = prev_thumb[p + 2] - cur_thumb[p + 2]
                        tsum += (dr if dr >= 0 else -dr) + (dg if dg >= 0 else -dg) + (db if db >= 0 else -db)
                        tcnt += 3
                if tcnt and (tsum / float(tcnt)) > tile_noise_l1:
                    changed_tiles += 1
                    row_hits.add(tr)
                    col_hits.add(tc)
        metrics["changed_tiles"] = changed_tiles
        metrics["changed_rows"] = len(row_hits)
        metrics["changed_cols"] = len(col_hits)
        if action_kind == "scroll":
            metrics["scroll_shift"] = _compute_scroll_shift(prev_thumb, cur_thumb, tw=tw, th=th)

    if thumb_history:
        best_l1: float | None = None
        best_age: int | None = None
        n_hist = len(thumb_history)
        for idx in range(n_hist - 2, -1, -1):
            old = thumb_history[idx]
            if not old or len(old) != len(cur_thumb):
                continue
            age = n_hist - idx
            l1 = _thumb_mean_l1(old, cur_thumb)
            if best_l1 is None or l1 < best_l1:
                best_l1 = l1
                best_age = age
        if best_l1 is not None:
            metrics["history_min_l1"] = round(best_l1, 3)
            metrics["history_match_age"] = best_age
    return metrics


def classify_screen_change(
    metrics: dict[str, Any],
    *,
    action_kind: str = "click",
    struct_changed: bool = False,
    is_action: bool = True,
    raw_same: bool = False,
) -> tuple[str, str]:
    """Classify frame change into: none, micro_visual, local_ui, scroll_moved, structural.

    Order prevents false `cyclic_repeat` flags on legitimate tab revisits or small ROI edits:
      1. struct_changed -> structural
      2. scroll -> scroll_moved (or none when at top/bottom with no move)
      3. local_ui (full-res ROI around click/type target)
      4. whole-frame 16x9 tiles + dHash64 -> structural / micro_visual / none
    Unproductive looping is tracked at the agent layer via (prev_sid, coarse_action_sig) -> cur_sid.
    """
    if not is_action:
        return "none", "screenshot"
    if struct_changed:
        return "structural", "window_changed"
    if raw_same:
        return "none", "identical_frame"
    mean_l1 = metrics.get("mean_l1")
    if mean_l1 is None:
        return "structural", "first_frame"
    mean_l1_f = float(mean_l1)
    tiles = int(metrics.get("changed_tiles") or 0)
    rows = int(metrics.get("changed_rows") or 0)
    cols = int(metrics.get("changed_cols") or 0)
    dhash_dist = metrics.get("dhash_dist")
    dhash_dist_i = int(dhash_dist) if dhash_dist is not None else 0

    if action_kind == "scroll":
        ss = metrics.get("scroll_shift")
        if isinstance(ss, dict) and ss.get("best_shift", 0) != 0 and float(ss.get("shift_gain", 0.0)) >= max(3.0, 0.25 * mean_l1_f):
            return "scroll_moved", f"shift={ss['best_shift']},gain={ss['shift_gain']:.1f}"
        if mean_l1_f < 0.15 and tiles == 0:
            return "none", "scroll_no_move"

    roi_frac = metrics.get("roi_changed_frac_full")
    if roi_frac is None:
        roi_frac = metrics.get("roi_active_frac")
    roi_frac_f = float(roi_frac or 0.0)
    roi_l1 = metrics.get("roi_l1_full")
    if roi_l1 is None:
        roi_l1 = metrics.get("roi_l1")
    roi_l1_f = float(roi_l1 or 0.0)

    # Full-frame structural changes take priority if major layout/page switch happened.
    if rows >= 3 or tiles >= 6 or dhash_dist_i >= 8 or mean_l1_f >= 8.0:
        return "structural", f"tiles={tiles},r={rows},c={cols},dh={dhash_dist_i}"

    # Local UI edits (checkboxes, dropdowns, salary cell edit 0.39% global / 13.8% ROI)
    # must never be blurred away by thumbnail downsampling.
    if roi_frac_f >= 0.0015 or roi_l1_f >= 2.0:
        return "local_ui", f"roi={roi_frac_f * 100.0:.2f}%,l1={roi_l1_f:.1f}"

    if mean_l1_f < 0.15 and tiles == 0:
        return "none", f"l1={mean_l1_f:.2f}"
    return "micro_visual", f"tiles={tiles},r={rows},c={cols},l1={mean_l1_f:.2f}"


def extract_click_roi(
    raw_bytes: bytes,
    click_xy: tuple[int, int],
    *,
    radius: int = ROI_RADIUS,
    use_pil: bool | None = None,
) -> tuple[int, int, int, int, bytes] | None:
    """Decode PNG and crop a local square ROI around `click_xy`."""
    decoded = _decode_png_rgb(raw_bytes, use_pil=use_pil)
    if decoded is None:
        return None
    w, h, rgb = decoded
    return _extract_roi_bytes(w, h, rgb, click_xy, radius=radius)


def compute_roi_changed(
    prev_raw_png: bytes | None,
    cur_raw_png: bytes | None,
    click_xy: tuple[int, int] | None,
    *,
    radius: int = ROI_RADIUS,
    threshold: int = 12,
    min_pct: float = 0.15,
    use_pil: bool | None = None,
) -> bool:
    """Return True if the local ROI around `click_xy` changed meaningfully between two PNG frames."""
    if not prev_raw_png or not cur_raw_png or click_xy is None:
        return False
    prev_roi = extract_click_roi(prev_raw_png, click_xy, radius=radius, use_pil=use_pil)
    cur_roi = extract_click_roi(cur_raw_png, click_xy, radius=radius, use_pil=use_pil)
    diff = compute_roi_diff_pct(prev_roi, cur_roi, threshold=threshold, use_pil=use_pil)
    return diff is not None and diff >= min_pct


def crop_png_region(
    png_bytes: bytes,
    x: int,
    y: int,
    w: int,
    h: int,
    *,
    use_pil: bool | None = None,
) -> tuple[bytes, tuple[int, int, int, int], bool]:
    """Crop a 1:1 native-resolution region `(x, y, w, h)` from PNG bytes with safe bounds clamping.

    Returns `(cropped_png_bytes, (x0, y0, x1, y1), ok)`.
    """
    if not png_bytes or not png_bytes.startswith(_PNG_SIG):
        return png_bytes, (0, 0, 0, 0), False
    if int(w) <= 0 or int(h) <= 0:
        return png_bytes, (0, 0, 0, 0), False

    if _should_use_pil(use_pil):
        try:
            with Image.open(io.BytesIO(png_bytes)) as im:
                iw, ih = im.size
                if iw <= 0 or ih <= 0:
                    return png_bytes, (0, 0, 0, 0), False
                x0 = max(0, min(iw - 1, int(x)))
                y0 = max(0, min(ih - 1, int(y)))
                x1 = max(x0 + 1, min(iw, int(x) + int(w)))
                y1 = max(y0 + 1, min(ih, int(y) + int(h)))
                cropped = im.crop((x0, y0, x1, y1))
                buf = io.BytesIO()
                cropped.save(buf, format="PNG", compress_level=1)
                return buf.getvalue(), (x0, y0, x1, y1), True
        except Exception:
            pass

    decoded = _decode_png_rgb(png_bytes, use_pil=False)
    if decoded is None:
        return png_bytes, (0, 0, 0, 0), False
    iw, ih, rgb = decoded
    x0 = max(0, min(iw - 1, int(x)))
    y0 = max(0, min(ih - 1, int(y)))
    x1 = max(x0 + 1, min(iw, int(x) + int(w)))
    y1 = max(y0 + 1, min(ih, int(y) + int(h)))
    cw = x1 - x0
    ch = y1 - y0
    stride = iw * 3
    row_len = cw * 3
    out_rgb = bytearray(ch * row_len)
    mv = memoryview(rgb)
    dst = 0
    for row_y in range(y0, y1):
        src = row_y * stride + x0 * 3
        out_rgb[dst : dst + row_len] = mv[src : src + row_len]
        dst += row_len
    return _encode_png_rgb(cw, ch, out_rgb, level=1), (x0, y0, x1, y1), True


def _draw_crosshair(rgb: bytearray, stride: int, w: int, h: int, cx: int, cy: int) -> None:
    # Hollow square ring (radius 10px) + 4 outer ticks (8..22px); center 0..7px stays untouched.
    for d in range(8, 23):
        _blend_px(rgb, stride, w, h, cx + d, cy, 255, 25, 25, 9, 10)
        _blend_px(rgb, stride, w, h, cx - d, cy, 255, 25, 25, 9, 10)
        _blend_px(rgb, stride, w, h, cx, cy + d, 255, 25, 25, 9, 10)
        _blend_px(rgb, stride, w, h, cx, cy - d, 255, 25, 25, 9, 10)
    for dx in range(-10, 11):
        _blend_px(rgb, stride, w, h, cx + dx, cy - 10, 255, 25, 25, 9, 10)
        _blend_px(rgb, stride, w, h, cx + dx, cy + 10, 255, 25, 25, 9, 10)
    for dy in range(-9, 10):
        _blend_px(rgb, stride, w, h, cx - 10, cy + dy, 255, 25, 25, 9, 10)
        _blend_px(rgb, stride, w, h, cx + 10, cy + dy, 255, 25, 25, 9, 10)


def _overlay_pil(
    raw_bytes: bytes,
    *,
    click_xy: tuple[int, int] | None = None,
    step: int = 100,
    prev_frame: tuple[int, int, bytes] | None = None,
    frame_out: list[tuple[int, int, bytes]] | None = None,
    roi_diff_out: list[float] | None = None,
    roi_stats_out: list[tuple[float, float]] | None = None,
    roi_radius: int = ROI_RADIUS,
) -> tuple[bytes, int, int, bytes | None, bool] | None:
    try:
        with Image.open(io.BytesIO(raw_bytes)) as src:
            if src.mode != "RGB":
                im = src.convert("RGB")
            else:
                im = src.copy()
    except Exception:
        return None
    w, h = im.size
    if w <= 0 or h <= 0 or w * h > 4_000_000:
        return None

    thumb = _compute_thumb_pil(im)
    need_rgb_bytes = (
        frame_out is not None
        or ((roi_diff_out is not None or roi_stats_out is not None) and prev_frame is not None and click_xy is not None)
    )
    if need_rgb_bytes:
        rgb_bytes = im.tobytes()
        if (roi_diff_out is not None or roi_stats_out is not None) and prev_frame is not None and click_xy is not None:
            pw, ph, prgb = prev_frame
            if pw == w and ph == h:
                prev_roi = _extract_roi_bytes(w, h, prgb, click_xy, radius=roi_radius)
                cur_roi = _extract_roi_bytes(w, h, rgb_bytes, click_xy, radius=roi_radius)
                rd, rl1 = compute_roi_stats(prev_roi, cur_roi, use_pil=True)
                if rd is not None and roi_diff_out is not None:
                    roi_diff_out.append(rd)
                if rd is not None and rl1 is not None and roi_stats_out is not None:
                    roi_stats_out.append((rd, rl1))
        if frame_out is not None:
            frame_out.append((w, h, rgb_bytes))

    # Draw semi-transparent cyan grid + compact border labels + hollow red crosshair directly on RGB image
    # (avoids allocating a full-frame 1280x720 RGBA overlay + alpha_composite copy).
    draw = ImageDraw.Draw(im, "RGBA")
    font = ImageFont.load_default()
    grid_color = (0, 140, 255, 56)  # ~22% alpha
    label_bg = (0, 0, 0, 155)
    label_fg = (255, 235, 0, 255)
    tick_color = (255, 220, 0, 178)

    for x in range(step, w, step):
        draw.line([(x, 0), (x, h - 1)], fill=grid_color, width=1)
        lbl = str(x)
        tw = len(lbl) * 6 + 2
        draw.rectangle([x + 1, 0, x + 1 + tw, 11], fill=label_bg)
        draw.text((x + 2, 0), lbl, fill=label_fg, font=font)
        if h >= 300:
            draw.rectangle([x + 1, h - 12, x + 1 + tw, h - 1], fill=label_bg)
            draw.text((x + 2, h - 11), lbl, fill=label_fg, font=font)

    for y in range(step, h, step):
        draw.line([(0, y), (w - 1, y)], fill=grid_color, width=1)
        lbl = str(y)
        tw = len(lbl) * 6 + 2
        draw.rectangle([0, y + 1, tw, y + 12], fill=label_bg)
        draw.text((1, y + 1), lbl, fill=label_fg, font=font)
        if w >= 400:
            rx = max(0, w - tw - 1)
            draw.rectangle([rx, y + 1, w - 1, y + 12], fill=label_bg)
            draw.text((rx + 1, y + 1), lbl, fill=label_fg, font=font)

    half = step // 2
    if half >= 25:
        for x in range(half, w, step):
            draw.line([(x, 0), (x, min(7, h - 1))], fill=tick_color, width=1)
            draw.line([(x, max(0, h - 8)), (x, h - 1)], fill=tick_color, width=1)
        for y in range(half, h, step):
            draw.line([(0, y), (min(7, w - 1), y)], fill=tick_color, width=1)
            draw.line([(max(0, w - 8), y), (w - 1, y)], fill=tick_color, width=1)

    if click_xy is not None:
        cx, cy = int(click_xy[0]), int(click_xy[1])
        if 0 <= cx < w and 0 <= cy < h:
            cross_color = (255, 25, 25, 230)
            draw.rectangle([cx - 10, cy - 10, cx + 10, cy + 10], outline=cross_color, width=1)
            draw.line([(cx + 8, cy), (cx + 22, cy)], fill=cross_color, width=1)
            draw.line([(cx - 22, cy), (cx - 8, cy)], fill=cross_color, width=1)
            draw.line([(cx, cy + 8), (cx, cy + 22)], fill=cross_color, width=1)
            draw.line([(cx, cy - 22), (cx, cy - 8)], fill=cross_color, width=1)

    buf = io.BytesIO()
    im.save(buf, format="PNG", compress_level=1)
    return buf.getvalue(), w, h, thumb, True


def overlay_png_grid(
    raw_bytes: bytes,
    *,
    click_xy: tuple[int, int] | None = None,
    step: int = 100,
    prev_frame: tuple[int, int, bytes] | None = None,
    frame_out: list[tuple[int, int, bytes]] | None = None,
    roi_diff_out: list[float] | None = None,
    roi_stats_out: list[tuple[float, float]] | None = None,
    roi_radius: int = ROI_RADIUS,
    use_pil: bool | None = None,
) -> tuple[bytes, int, int, bytes | None, bool]:
    """Overlay a subtle 100px coordinate grid, compact border-only yellow labels, and hollow red click crosshair.

    Returns (out_png_bytes, width, height, thumb_bytes, overlaid_ok).
    Optional `prev_frame`/`frame_out`/`roi_diff_out`/`roi_stats_out` reuse the single decoded RGB buffer.
    """
    if _should_use_pil(use_pil):
        pil_res = _overlay_pil(
            raw_bytes,
            click_xy=click_xy,
            step=step,
            prev_frame=prev_frame,
            frame_out=frame_out,
            roi_diff_out=roi_diff_out,
            roi_stats_out=roi_stats_out,
            roi_radius=roi_radius,
        )
        if pil_res is not None:
            return pil_res

    decoded = _decode_png_rgb(raw_bytes, use_pil=False)
    if decoded is None:
        return raw_bytes, 0, 0, None, False
    w, h, rgb = decoded
    thumb = _compute_thumb(w, h, rgb)
    if (roi_diff_out is not None or roi_stats_out is not None) and prev_frame is not None and click_xy is not None:
        pw, ph, prgb = prev_frame
        if pw == w and ph == h:
            prev_roi = _extract_roi_bytes(w, h, prgb, click_xy, radius=roi_radius)
            cur_roi = _extract_roi_bytes(w, h, rgb, click_xy, radius=roi_radius)
            rd, rl1 = compute_roi_stats(prev_roi, cur_roi, use_pil=False)
            if rd is not None and roi_diff_out is not None:
                roi_diff_out.append(rd)
            if rd is not None and rl1 is not None and roi_stats_out is not None:
                roi_stats_out.append((rd, rl1))
    if frame_out is not None:
        frame_out.append((w, h, bytes(rgb)))
    stride = w * 3

    for x in range(step, w, step):
        for y in range(h):
            p = y * stride + x * 3
            rgb[p] = (rgb[p] * 78) // 100
            rgb[p + 1] = (rgb[p + 1] * 78 + 140 * 22) // 100
            rgb[p + 2] = (rgb[p + 2] * 78 + 255 * 22) // 100
        _draw_label(rgb, stride, w, h, x + 2, 1, str(x), scale=1)
        if h >= 300:
            _draw_label(rgb, stride, w, h, x + 2, h - 8, str(x), scale=1)

    for y in range(step, h, step):
        roff = y * stride
        for x in range(w):
            p = roff + x * 3
            rgb[p] = (rgb[p] * 78) // 100
            rgb[p + 1] = (rgb[p + 1] * 78 + 140 * 22) // 100
            rgb[p + 2] = (rgb[p + 2] * 78 + 255 * 22) // 100
        _draw_label(rgb, stride, w, h, 1, y + 2, str(y), scale=1)
        if w >= 400:
            lbl = str(y)
            _draw_label(rgb, stride, w, h, w - (len(lbl) * 4 + 2), y + 2, lbl, scale=1)

    half = step // 2
    if half >= 25:
        for x in range(half, w, step):
            for y in range(0, min(8, h)):
                _blend_px(rgb, stride, w, h, x, y, 255, 220, 0, 7, 10)
            for y in range(max(0, h - 8), h):
                _blend_px(rgb, stride, w, h, x, y, 255, 220, 0, 7, 10)
        for y in range(half, h, step):
            for x in range(0, min(8, w)):
                _blend_px(rgb, stride, w, h, x, y, 255, 220, 0, 7, 10)
            for x in range(max(0, w - 8), w):
                _blend_px(rgb, stride, w, h, x, y, 255, 220, 0, 7, 10)

    if click_xy is not None:
        cx, cy = int(click_xy[0]), int(click_xy[1])
        if 0 <= cx < w and 0 <= cy < h:
            _draw_crosshair(rgb, stride, w, h, cx, cy)

    out_bytes = _encode_png_rgb(w, h, rgb, level=1)
    return out_bytes, w, h, thumb, True


def overlay_data_url_grid(
    data_url: str,
    *,
    click_xy: tuple[int, int] | None = None,
    step: int = 100,
    prev_frame: tuple[int, int, bytes] | None = None,
    frame_out: list[tuple[int, int, bytes]] | None = None,
    roi_diff_out: list[float] | None = None,
    roi_stats_out: list[tuple[float, float]] | None = None,
    roi_radius: int = ROI_RADIUS,
    use_pil: bool | None = None,
) -> tuple[str, int, int, bytes | None, bool]:
    """Apply `overlay_png_grid` to a `data:image/png;base64,...` URL."""
    prefix = "data:image/png;base64,"
    if not data_url.startswith(prefix):
        return data_url, 0, 0, None, False
    try:
        raw = base64.b64decode(data_url[len(prefix) :])
    except Exception:
        return data_url, 0, 0, None, False
    out_bytes, w, h, thumb, ok = overlay_png_grid(
        raw,
        click_xy=click_xy,
        step=step,
        prev_frame=prev_frame,
        frame_out=frame_out,
        roi_diff_out=roi_diff_out,
        roi_stats_out=roi_stats_out,
        roi_radius=roi_radius,
        use_pil=use_pil,
    )
    if not ok:
        return data_url, w, h, thumb, False
    b64 = base64.b64encode(out_bytes).decode("ascii")
    return prefix + b64, w, h, thumb, True


def stitch_scroll_frames(
    frames: list[bytes],
    *,
    max_height: int = 2160,
    use_pil: bool | None = None,
) -> tuple[bytes, int, int, bool]:
    """Stitch 1..4 scroll screenshots into one readable image (no grid overlay).

    - 1 frame: returns the frame as-is.
    - 2 frames: vertical stack scaled to fit `max_height`.
    - 3-4 frames: balanced 2x2 grid with crisp P1..P4 corner labels for VLM legibility.
    Falls back to returning the last frame when Pillow is unavailable.
    """
    valid = [f for f in frames if f and f.startswith(_PNG_SIG)]
    if not valid:
        return b"", 0, 0, False
    valid = valid[:4]
    if len(valid) == 1:
        if _should_use_pil(use_pil):
            try:
                with Image.open(io.BytesIO(valid[0])) as im0:
                    return valid[0], im0.size[0], im0.size[1], True
            except Exception:
                pass
        return valid[0], 0, 0, True

    if not _should_use_pil(use_pil):
        return valid[-1], 0, 0, False

    try:
        imgs: list[Any] = []
        for raw in valid:
            with Image.open(io.BytesIO(raw)) as im:
                imgs.append(im.convert("RGB"))
        w0, h0 = imgs[0].size
        n = len(imgs)
        if n == 2:
            cols, rows = 1, 2
            canvas_w = w0
            canvas_h = h0 * 2
        else:
            cols, rows = 2, 2
            canvas_w = w0 * 2
            canvas_h = h0 * 2

        scale = 1.0
        if canvas_h > max_height:
            scale = min(scale, max_height / float(canvas_h))
        tw = max(1, int(w0 * scale))
        th = max(1, int(h0 * scale))
        out_w = tw * cols
        out_h = th * rows
        canvas = Image.new("RGB", (out_w, out_h), (24, 24, 24))
        draw = ImageDraw.Draw(canvas)
        font = ImageFont.load_default()
        for idx, im in enumerate(imgs):
            r = idx // cols
            c = idx % cols
            tile = im if im.size == (tw, th) else im.resize((tw, th), Image.BILINEAR)
            ox, oy = c * tw, r * th
            canvas.paste(tile, (ox, oy))
            lbl = f"P{idx + 1}"
            draw.rectangle([ox + 2, oy + 2, ox + 26, oy + 16], fill=(0, 0, 0))
            draw.text((ox + 6, oy + 3), lbl, fill=(255, 235, 0), font=font)
        buf = io.BytesIO()
        canvas.save(buf, format="PNG", compress_level=1)
        return buf.getvalue(), out_w, out_h, True
    except Exception:
        return valid[-1], 0, 0, False


def check_batch_surprise(
    prev_png: bytes,
    cur_png: bytes,
    prev_xy: tuple[int, int] | None = None,
    *,
    expect_nav: bool = False,
    use_pil: bool | None = None,
) -> tuple[bool, str]:
    """Detect surprise state during multi-step GUI batch execution (Abort-on-Surprise).

    Returns `(should_abort, reason)`:
      - `no_change`: screen stayed frozen (`mean_l1 < 0.2` and `roi_changed_frac_full < 0.005`).
      - `unexpected_modal`: large sudden center change (`diff >= 18%`) when not expecting page nav.
    """
    if not prev_png or not cur_png:
        return False, ""
    if prev_png == cur_png:
        return True, "no_change(identical)"
    d1 = _decode_png_rgb(prev_png, use_pil=use_pil)
    d2 = _decode_png_rgb(cur_png, use_pil=use_pil)
    if d1 is None or d2 is None:
        return False, ""
    w1, h1, rgb1 = d1
    w2, h2, rgb2 = d2
    if (w1, h1) != (w2, h2):
        return False, ""
    th1 = _compute_thumb(w1, h1, rgb1)
    th2 = _compute_thumb(w2, h2, rgb2)
    mean_l1 = _thumb_mean_l1(th1, th2)
    diff_pct = compute_frame_diff_pct(th1, th2) or 0.0
    roi_frac = 0.0
    if prev_xy is not None:
        r1 = _extract_roi_bytes(w1, h1, rgb1, prev_xy, radius=ROI_RADIUS)
        r2 = _extract_roi_bytes(w2, h2, rgb2, prev_xy, radius=ROI_RADIUS)
        rd, _ = compute_roi_stats(r1, r2, use_pil=use_pil)
        roi_frac = (rd or 0.0) / 100.0
    if mean_l1 < 0.2 and roi_frac < 0.005:
        return True, f"no_change(l1={mean_l1:.2f},roi={roi_frac * 100:.2f}%)"
    if not expect_nav and diff_pct >= 18.0:
        return True, f"unexpected_modal(diff={diff_pct:.1f}%)"
    return False, ""
