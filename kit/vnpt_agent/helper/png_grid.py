"""Pillow-backed PNG coordinate grid, zoom-crop, click crosshair, dHash, and ROI diff."""
from __future__ import annotations

import base64
import binascii
import io
from typing import Any

from PIL import Image, ImageChops, ImageDraw, ImageFont, UnidentifiedImageError

_PNG_SIG = b"\x89PNG\r\n\x1a\n"

THUMB_W = 64
THUMB_H = 36
ROI_RADIUS = 80
TILE_COLS = 16
TILE_ROWS = 9
HISTORY_MAX = 5


def _decode_png_rgb(raw_bytes: bytes) -> tuple[int, int, bytearray] | None:
    """Decode PNG bytes to tightly packed RGB bytearray via Pillow."""
    if not raw_bytes.startswith(_PNG_SIG):
        return None
    try:
        with Image.open(io.BytesIO(raw_bytes)) as im:
            if im.mode != "RGB":
                im = im.convert("RGB")
            w, h = im.size
            if w <= 0 or h <= 0 or w * h > 4_000_000:
                return None
            return w, h, bytearray(im.tobytes())
    except (OSError, ValueError, binascii.Error, UnidentifiedImageError):
        return None


def _encode_png_rgb(w: int, h: int, rgb: bytearray | bytes, *, level: int = 1) -> bytes:
    """Encode RGB buffer to PNG bytes via Pillow."""
    buf = io.BytesIO()
    Image.frombytes("RGB", (w, h), bytes(rgb)).save(buf, format="PNG", compress_level=level)
    return buf.getvalue()


def _compute_thumb_pil(im: Any, tw: int = THUMB_W, th: int = THUMB_H) -> bytes:
    thumb_im = im.resize((tw, th), Image.BILINEAR)
    if thumb_im.mode != "RGB":
        thumb_im = thumb_im.convert("RGB")
    return thumb_im.tobytes()


def _compute_thumb(w: int, h: int, rgb: bytearray | bytes, tw: int = THUMB_W, th: int = THUMB_H) -> bytes:
    """Resize RGB buffer to a tw x th thumbnail via Pillow."""
    return _compute_thumb_pil(Image.frombytes("RGB", (w, h), bytes(rgb)), tw=tw, th=th)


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
    if rw <= 0 or rh <= 0 or rw * rh * 3 != n:
        rw, rh = n // 3, 1
    im1 = Image.frombytes("RGB", (rw, rh), bytes(b_prev))
    im2 = Image.frombytes("RGB", (rw, rh), bytes(b_cur))
    hist = ImageChops.difference(im1, im2).convert("L").histogram()
    total_px = rw * rh
    sum_l1 = sum(val * cnt for val, cnt in enumerate(hist))
    changed = sum(hist[threshold:])
    return round(100.0 * changed / total_px, 2), round(sum_l1 / float(total_px), 3)


def compute_roi_diff_pct(
    prev_roi: tuple[int, int, int, int, bytes] | bytes | None,
    cur_roi: tuple[int, int, int, int, bytes] | bytes | None,
    *,
    threshold: int = 12,
) -> float | None:
    """Return percentage (0..100) of ROI pixels whose mean RGB delta exceeds threshold."""
    pct, _ = compute_roi_stats(prev_roi, cur_roi, threshold=threshold)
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
) -> tuple[int, int, int, int, bytes] | None:
    """Decode PNG and crop a local square ROI around `click_xy`."""
    decoded = _decode_png_rgb(raw_bytes)
    if decoded is None:
        return None
    w, h, rgb = decoded
    return _extract_roi_bytes(w, h, rgb, click_xy, radius=radius)


def crop_png_region(
    png_bytes: bytes,
    x: int,
    y: int,
    w: int,
    h: int,
) -> tuple[bytes, tuple[int, int, int, int], bool]:
    """Crop a 1:1 native-resolution region, rejecting crops narrower than 28 pixels.

    Returns `(cropped_png_bytes, (x0, y0, x1, y1), ok)`.
    """
    if not png_bytes or not png_bytes.startswith(_PNG_SIG) or int(w) <= 0 or int(h) <= 0:
        return png_bytes, (0, 0, 0, 0), False
    try:
        with Image.open(io.BytesIO(png_bytes)) as im:
            iw, ih = im.size
            if iw <= 0 or ih <= 0:
                return png_bytes, (0, 0, 0, 0), False
            if int(x) >= iw or int(y) >= ih:
                return png_bytes, (0, 0, 0, 0), False
            x0 = max(0, min(iw - 1, int(x)))
            y0 = max(0, min(ih - 1, int(y)))
            x1 = max(x0 + 1, min(iw, int(x) + int(w)))
            y1 = max(y0 + 1, min(ih, int(y) + int(h)))
            if x1 - x0 < 28 or y1 - y0 < 28:
                return png_bytes, (0, 0, 0, 0), False
            buf = io.BytesIO()
            im.crop((x0, y0, x1, y1)).save(buf, format="PNG", compress_level=1)
            return buf.getvalue(), (x0, y0, x1, y1), True
    except (OSError, ValueError, binascii.Error, UnidentifiedImageError):
        return png_bytes, (0, 0, 0, 0), False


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
) -> tuple[bytes, int, int, bytes | None, bool]:
    """Overlay a subtle 100px coordinate grid, compact border-only yellow labels, and hollow red click crosshair."""
    try:
        with Image.open(io.BytesIO(raw_bytes)) as src:
            im = src.convert("RGB") if src.mode != "RGB" else src.copy()
    except (OSError, ValueError, binascii.Error, UnidentifiedImageError):
        return raw_bytes, 0, 0, None, False
    w, h = im.size
    if w <= 0 or h <= 0 or w * h > 4_000_000:
        return raw_bytes, 0, 0, None, False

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
                rd, rl1 = compute_roi_stats(prev_roi, cur_roi)
                if rd is not None and roi_diff_out is not None:
                    roi_diff_out.append(rd)
                if rd is not None and rl1 is not None and roi_stats_out is not None:
                    roi_stats_out.append((rd, rl1))
        if frame_out is not None:
            frame_out.append((w, h, rgb_bytes))

    draw = ImageDraw.Draw(im, "RGBA")
    font = ImageFont.load_default()
    grid_color = (0, 140, 255, 56)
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
) -> tuple[str, int, int, bytes | None, bool]:
    """Apply `overlay_png_grid` to a `data:image/png;base64,...` URL."""
    prefix = "data:image/png;base64,"
    if not data_url.startswith(prefix):
        return data_url, 0, 0, None, False
    try:
        raw = base64.b64decode(data_url[len(prefix) :])
    except (OSError, ValueError, binascii.Error, UnidentifiedImageError):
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
    )
    if not ok:
        return data_url, w, h, thumb, False
    b64 = base64.b64encode(out_bytes).decode("ascii")
    return prefix + b64, w, h, thumb, True


def stitch_scroll_frames(
    frames: list[bytes],
    *,
    max_height: int = 2160,
) -> tuple[bytes, int, int, bool]:
    """Stitch 1..4 scroll screenshots into one readable image (no grid overlay)."""
    valid = [f for f in frames if f and f.startswith(_PNG_SIG)][:4]
    if not valid:
        return b"", 0, 0, False
    if len(valid) == 1:
        try:
            with Image.open(io.BytesIO(valid[0])) as im0:
                return valid[0], im0.size[0], im0.size[1], True
        except (OSError, ValueError, binascii.Error, UnidentifiedImageError):
            return valid[0], 0, 0, True
    try:
        imgs = []
        for raw in valid:
            with Image.open(io.BytesIO(raw)) as im:
                imgs.append(im.convert("RGB"))
        w0, h0 = imgs[0].size
        cols, rows = (1, 2) if len(imgs) == 2 else (2, 2)
        canvas_h = h0 * rows
        scale = min(1.0, max_height / float(canvas_h)) if canvas_h > max_height else 1.0
        tw = max(1, int(w0 * scale))
        th = max(1, int(h0 * scale))
        out_w, out_h = tw * cols, th * rows
        canvas = Image.new("RGB", (out_w, out_h), (24, 24, 24))
        draw = ImageDraw.Draw(canvas)
        font = ImageFont.load_default()
        for idx, im in enumerate(imgs):
            tile = im if im.size == (tw, th) else im.resize((tw, th), Image.BILINEAR)
            ox, oy = (idx % cols) * tw, (idx // cols) * th
            canvas.paste(tile, (ox, oy))
            draw.rectangle([ox + 2, oy + 2, ox + 26, oy + 16], fill=(0, 0, 0))
            draw.text((ox + 6, oy + 3), f"P{idx + 1}", fill=(255, 235, 0), font=font)
        buf = io.BytesIO()
        canvas.save(buf, format="PNG", compress_level=1)
        return buf.getvalue(), out_w, out_h, True
    except (OSError, ValueError, binascii.Error, UnidentifiedImageError):
        return valid[-1], 0, 0, False


def check_batch_surprise(
    prev_png: bytes,
    cur_png: bytes,
    prev_xy: tuple[int, int] | None = None,
    *,
    expect_nav: bool = False,
) -> tuple[bool, str]:
    """Detect surprise state during multi-step GUI batch execution (Abort-on-Surprise)."""
    if not prev_png or not cur_png:
        return False, ""
    if prev_png == cur_png:
        return True, "no_change(identical)"
    d1 = _decode_png_rgb(prev_png)
    d2 = _decode_png_rgb(cur_png)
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
        rd, _ = compute_roi_stats(r1, r2)
        roi_frac = (rd or 0.0) / 100.0
    if mean_l1 < 0.2 and roi_frac < 0.005:
        return True, f"no_change(l1={mean_l1:.2f},roi={roi_frac * 100:.2f}%)"
    if not expect_nav and diff_pct >= 18.0:
        return True, f"unexpected_modal(diff={diff_pct:.1f}%)"
    return False, ""
