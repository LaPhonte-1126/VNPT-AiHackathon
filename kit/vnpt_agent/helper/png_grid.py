"""Pure-Python stdlib PNG coordinate grid, click crosshair overlay, and thumbnail diff.

Works on the host with zero external dependencies (no PIL/Pillow or ImageMagick required).
"""
from __future__ import annotations

import base64
import struct
import zlib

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


def _decode_png_rgb(raw_bytes: bytes) -> tuple[int, int, bytearray] | None:
    """Decode non-interlaced 8-bit PNG (gray/RGB/RGBA/GA/palette) to tightly packed RGB bytearray."""
    if not raw_bytes.startswith(_PNG_SIG):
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
    if color_type == 6:  # RGBA -> RGB (over white)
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


def _encode_png_rgb(w: int, h: int, rgb: bytearray, *, level: int = 1) -> bytes:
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


def _compute_thumb(w: int, h: int, rgb: bytearray, tw: int = THUMB_W, th: int = THUMB_H) -> bytes:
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


def compute_frame_diff_pct(prev_thumb: bytes | None, cur_thumb: bytes | None, *, threshold: int = 12) -> float | None:
    """Return percentage (0..100) of sampled thumbnail cells whose mean RGB delta exceeds threshold."""
    if not prev_thumb or not cur_thumb or len(prev_thumb) != len(cur_thumb):
        return None
    cells = len(prev_thumb) // 3
    if cells == 0:
        return None
    changed = 0
    for i in range(0, len(prev_thumb), 3):
        dr = abs(prev_thumb[i] - cur_thumb[i])
        dg = abs(prev_thumb[i + 1] - cur_thumb[i + 1])
        db = abs(prev_thumb[i + 2] - cur_thumb[i + 2])
        if (dr + dg + db) >= threshold * 3:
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


def _draw_label(rgb: bytearray, stride: int, w: int, h: int, x: int, y: int, text: str, scale: int = 2) -> None:
    tw = len(text) * 4 * scale + 2
    th = 5 * scale + 4
    _draw_rect_dark(rgb, stride, w, h, x - 2, y - 2, x + tw, y + th)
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


def compute_roi_diff_pct(
    prev_roi: tuple[int, int, int, int, bytes] | bytes | None,
    cur_roi: tuple[int, int, int, int, bytes] | bytes | None,
    *,
    threshold: int = 12,
) -> float | None:
    """Return percentage (0..100) of ROI pixels whose mean RGB delta exceeds threshold."""
    if not prev_roi or not cur_roi:
        return None
    if isinstance(prev_roi, tuple) and isinstance(cur_roi, tuple):
        if prev_roi[:4] != cur_roi[:4]:
            return None
        b_prev, b_cur = prev_roi[4], cur_roi[4]
    else:
        b_prev, b_cur = prev_roi, cur_roi
    if not isinstance(b_prev, (bytes, bytearray)) or not isinstance(b_cur, (bytes, bytearray)):
        return None
    n = len(b_prev)
    if n == 0 or n != len(b_cur) or n % 3 != 0:
        return None
    # Sample every pixel for small ROIs; stride=2 for larger ROIs (~<=6400 samples, <2ms).
    total_px = n // 3
    byte_step = 3 if total_px <= 6400 else 6
    thresh3 = threshold * 3
    changed = 0
    sampled = 0
    for i in range(0, n, byte_step):
        dr = b_prev[i] - b_cur[i]
        if dr < 0:
            dr = -dr
        dg = b_prev[i + 1] - b_cur[i + 1]
        if dg < 0:
            dg = -dg
        db = b_prev[i + 2] - b_cur[i + 2]
        if db < 0:
            db = -db
        if dr + dg + db >= thresh3:
            changed += 1
        sampled += 1
    return round(100.0 * changed / sampled, 2) if sampled else None


def extract_click_roi(
    raw_bytes: bytes,
    click_xy: tuple[int, int],
    *,
    radius: int = ROI_RADIUS,
) -> tuple[int, int, int, int, bytes] | None:
    """Decode PNG and crop a local square ROI around `click_xy`."""
    decoded = _decode_png_rgb(raw_bytes)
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
) -> bool:
    """Return True if the local ROI around `click_xy` changed meaningfully between two PNG frames."""
    if not prev_raw_png or not cur_raw_png or click_xy is None:
        return False
    prev_roi = extract_click_roi(prev_raw_png, click_xy, radius=radius)
    cur_roi = extract_click_roi(cur_raw_png, click_xy, radius=radius)
    diff = compute_roi_diff_pct(prev_roi, cur_roi, threshold=threshold)
    return diff is not None and diff >= min_pct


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


def overlay_png_grid(
    raw_bytes: bytes,
    *,
    click_xy: tuple[int, int] | None = None,
    step: int = 100,
    prev_frame: tuple[int, int, bytes] | None = None,
    frame_out: list[tuple[int, int, bytes]] | None = None,
    roi_diff_out: list[float] | None = None,
    roi_radius: int = ROI_RADIUS,
) -> tuple[bytes, int, int, bytes | None, bool]:
    """Overlay a subtle 100px coordinate grid, border-only yellow ruler labels, and hollow red click crosshair.

    Returns (out_png_bytes, width, height, thumb_bytes, overlaid_ok).
    Optional `prev_frame`/`frame_out`/`roi_diff_out` reuse the single decoded RGB buffer for zero-extra-decode ROI diff.
    """
    decoded = _decode_png_rgb(raw_bytes)
    if decoded is None:
        return raw_bytes, 0, 0, None, False
    w, h, rgb = decoded
    thumb = _compute_thumb(w, h, rgb)
    if roi_diff_out is not None and prev_frame is not None and click_xy is not None:
        pw, ph, prgb = prev_frame
        if pw == w and ph == h:
            prev_roi = _extract_roi_bytes(w, h, prgb, click_xy, radius=roi_radius)
            cur_roi = _extract_roi_bytes(w, h, rgb, click_xy, radius=roi_radius)
            rd = compute_roi_diff_pct(prev_roi, cur_roi)
            if rd is not None:
                roi_diff_out.append(rd)
    if frame_out is not None:
        frame_out.append((w, h, bytes(rgb)))
    stride = w * 3

    # Subtle cyan-blue major grid lines (~22% alpha) every `step` px; yellow labels strictly at outer borders.
    for x in range(step, w, step):
        for y in range(h):
            p = y * stride + x * 3
            rgb[p] = (rgb[p] * 78) // 100
            rgb[p + 1] = (rgb[p + 1] * 78 + 140 * 22) // 100
            rgb[p + 2] = (rgb[p + 2] * 78 + 255 * 22) // 100
        _draw_label(rgb, stride, w, h, x + 3, 4, str(x), scale=2)
        if h >= 300:
            _draw_label(rgb, stride, w, h, x + 3, h - 16, str(x), scale=2)

    for y in range(step, h, step):
        roff = y * stride
        for x in range(w):
            p = roff + x * 3
            rgb[p] = (rgb[p] * 78) // 100
            rgb[p + 1] = (rgb[p + 1] * 78 + 140 * 22) // 100
            rgb[p + 2] = (rgb[p + 2] * 78 + 255 * 22) // 100
        _draw_label(rgb, stride, w, h, 4, y + 3, str(y), scale=2)
        if w >= 400:
            lbl = str(y)
            _draw_label(rgb, stride, w, h, w - (len(lbl) * 8 + 6), y + 3, lbl, scale=2)

    # Minor 50px border ticks (non-intrusive aid for reading mid-row coordinates).
    half = step // 2
    if half >= 25:
        for x in range(half, w, step):
            for y in range(0, min(10, h)):
                _blend_px(rgb, stride, w, h, x, y, 255, 220, 0, 7, 10)
            for y in range(max(0, h - 10), h):
                _blend_px(rgb, stride, w, h, x, y, 255, 220, 0, 7, 10)
        for y in range(half, h, step):
            for x in range(0, min(10, w)):
                _blend_px(rgb, stride, w, h, x, y, 255, 220, 0, 7, 10)
            for x in range(max(0, w - 10), w):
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
    roi_radius: int = ROI_RADIUS,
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
        roi_radius=roi_radius,
    )
    if not ok:
        return data_url, w, h, thumb, False
    b64 = base64.b64encode(out_bytes).decode("ascii")
    return prefix + b64, w, h, thumb, True
