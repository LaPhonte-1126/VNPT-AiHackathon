from __future__ import annotations

import base64
import binascii
import hashlib
import io
import json
import math
import shlex
import unicodedata
from dataclasses import dataclass, field
from typing import Awaitable, Callable

from PIL import Image, ImageDraw, ImageFont, UnidentifiedImageError

def combine_out_err(out: str, err: str) -> str:
    """Combine stdout and stderr, ensuring stderr is never swallowed when stdout is non-empty."""
    if out.strip() and err.strip():
        return f"{out.rstrip()}\n[stderr]\n{err.lstrip()}"
    return out or err


@dataclass
class GuiState:
    last_sha: str = ""
    last_thumb: bytes | None = None
    seen_screens: dict[str, int] = field(default_factory=dict)
    writes: int = 0
    stuck: int = 0
    wait_stuck: int = 0
    low_diff_clicks: int = 0
    revisit_streak: int = 0
    last_click_xy: tuple[int, int] | None = None
    blocked_keys: list[str] = field(default_factory=list)
    native_size: tuple[int, int] = (1280, 720)


_GUI_API_KEY_ALIASES: dict[str, str] = {
    "return": "enter", "kp_enter": "enter", "enter": "enter",
    "escape": "esc", "esc": "esc",
    "page_down": "pagedown", "pagedown": "pagedown", "pgdn": "pagedown", "next": "pagedown",
    "page_up": "pageup", "pageup": "pageup", "pgup": "pageup", "prior": "pageup",
    "home": "home", "end": "end", "up": "up", "down": "down", "left": "left", "right": "right",
    "tab": "tab", "backspace": "backspace", "delete": "delete", "del": "delete", "space": "space",
    "control": "ctrl", "control_l": "ctrl", "control_r": "ctrl", "ctrl_l": "ctrl", "ctrl_r": "ctrl",
    "alt_l": "alt", "alt_r": "alt", "shift_l": "shift", "shift_r": "shift",
    "minus": "-", "plus": "=", "equal": "=", "equals": "=",
}

_X11_KEY_ALIASES: dict[str, str] = {
    "enter": "Return", "return": "Return", "kp_enter": "Return",
    "esc": "Escape", "escape": "Escape",
    "pagedown": "Page_Down", "page_down": "Page_Down", "pgdn": "Page_Down",
    "pageup": "Page_Up", "page_up": "Page_Up", "pgup": "Page_Up",
    "backspace": "BackSpace", "delete": "Delete", "del": "Delete",
    "tab": "Tab", "space": "space", "control": "ctrl",
}


def _x11_unicode_fallback_cmd(raw_text: str, display: str) -> str:
    """Type mixed ASCII/Vietnamese Unicode reliably with xdotool alone (preserves uppercase diacritics)."""
    cmds: list[str] = []
    ascii_buf: list[str] = []

    def flush_ascii() -> None:
        if ascii_buf:
            chunk = "".join(ascii_buf)
            ascii_buf.clear()
            cmds.append(f"DISPLAY={display} xdotool type --clearmodifiers --delay 15 -- {shlex.quote(chunk)}")

    for ch in raw_text:
        code = ord(ch)
        if 32 <= code <= 126:
            ascii_buf.append(ch)
        elif ch == "\n":
            flush_ascii()
            cmds.append(f"DISPLAY={display} xdotool key --clearmodifiers Return")
        elif ch == "\t":
            flush_ascii()
            cmds.append(f"DISPLAY={display} xdotool key --clearmodifiers Tab")
        else:
            flush_ascii()
            cmds.append(f"DISPLAY={display} xdotool key --clearmodifiers --delay 15 U{code:04X}")
    flush_ascii()
    return " && ".join(cmds) if cmds else "true"


def _draw_grid(image: Image.Image, *, origin: tuple[int, int] = (0, 0), src_size: tuple[int, int] | None = None) -> None:
    ox, oy = int(origin[0]), int(origin[1])
    w, h = image.size
    sw, sh = (int(src_size[0]), int(src_size[1])) if src_size else (w, h)
    if sw <= 0 or sh <= 0 or w <= 0 or h <= 0:
        return
    draw = ImageDraw.Draw(image)
    x0 = ((ox + 99) // 100) * 100
    for gx in range(x0, ox + sw + 1, 100):
        px = int(round((gx - ox) * w / sw))
        if 0 <= px < w:
            draw.line((px, 0, px, h), fill=(255, 215, 0), width=1)
    y0 = ((oy + 99) // 100) * 100
    for gy in range(y0, oy + sh + 1, 100):
        py = int(round((gy - oy) * h / sh))
        if 0 <= py < h:
            draw.line((0, py, w, py), fill=(255, 215, 0), width=1)
    font = ImageFont.load_default()
    for gx in range(x0, ox + sw + 1, 100):
        px = int(round((gx - ox) * w / sw))
        if 0 <= px < w:
            draw.text((px + 2, 2), str(gx), fill=(70, 130, 255), font=font)
    for gy in range(y0, oy + sh + 1, 100):
        py = int(round((gy - oy) * h / sh))
        if 0 <= py < h:
            draw.text((2, py + 2), str(gy), fill=(70, 130, 255), font=font)


def read_image_data_url(
    raw_bytes: bytes,
    *,
    max_dim: int = 1280,
    crop: dict | None = None,
    click_xy: tuple[int, int] | None = None,
    grid: bool = False,
) -> tuple[str | None, str, tuple[int, int]]:
    try:
        with Image.open(io.BytesIO(raw_bytes)) as source:
            source.load()
            image = source.convert("RGB")
            w, h = image.size
            x = y = 0
            if crop:
                x = int(crop.get("x", 0))
                y = int(crop.get("y", 0))
                cw = int(crop.get("w", w - x))
                ch = int(crop.get("h", h - y))
                if x < 0 or y < 0 or x >= w or y >= h:
                    return None, "crop ngoài phạm vi ảnh: start tọa độ không hợp lệ", (0, 0)
                right, bottom = min(w, x + max(0, cw)), min(h, y + max(0, ch))
                if right - x < 28 or bottom - y < 28:
                    return None, f"crop quá nhỏ: {max(0, right - x)}x{max(0, bottom - y)}, tối thiểu 28x28", (0, 0)
                image = image.crop((x, y, right, bottom))
            w, h = image.size
            if w < 28 or h < 28:
                return None, f"ảnh/crop quá nhỏ: {w}x{h}, tối thiểu 28x28", (0, 0)

            draw = ImageDraw.Draw(image)
            if grid:
                _draw_grid(image, origin=(x, y), src_size=(w, h))
            if click_xy:
                cx, cy = click_xy[0] - x, click_xy[1] - y
                if 0 <= cx < w and 0 <= cy < h:
                    draw.ellipse((cx - 8, cy - 8, cx + 8, cy + 8), outline=(220, 20, 60), width=2)
                    for box in ((cx - 24, cy, cx - 9, cy), (cx + 9, cy, cx + 24, cy),
                                (cx, cy - 24, cx, cy - 9), (cx, cy + 9, cx, cy + 24)):
                        draw.line(box, fill=(220, 20, 60), width=2)

            if max(w, h) > max_dim:
                scale = max_dim / float(max(w, h))
                image = image.resize((max(28, int(w * scale)), max(28, int(h * scale))), Image.Resampling.LANCZOS)
            output = io.BytesIO()
            image.save(output, format="PNG")
            url = "data:image/png;base64," + base64.b64encode(output.getvalue()).decode("ascii")
            return url, "ok", (image.width, image.height)
    except (OSError, ValueError, binascii.Error, UnidentifiedImageError) as exc:
        return None, f"không đọc được ảnh: {exc}", (0, 0)


def stitch_scroll_frames(frames: list[bytes], max_height: int = 2160) -> tuple[bytes, bool]:
    images = []
    for raw in frames[:4]:
        try:
            image = Image.open(io.BytesIO(raw)).convert("RGB")
            image.load()
            images.append(image.copy())
        except (OSError, ValueError, binascii.Error, UnidentifiedImageError):
            continue
    if not images:
        return b"", False
    cols = 2 if len(images) > 1 else 1
    rows = (len(images) + cols - 1) // cols
    cw, ch = max(i.width for i in images), max(i.height for i in images)
    canvas = Image.new("RGB", (cols * cw, rows * ch), (20, 20, 20))
    draw = ImageDraw.Draw(canvas)
    font = ImageFont.load_default()
    for index, image in enumerate(images):
        x, y = (index % cols) * cw, (index // cols) * ch
        canvas.paste(image, (x, y))
        draw.rectangle((x, y, x + 90, y + 24), fill=(0, 0, 0))
        draw.text((x + 8, y + 5), f"P{index + 1}", fill=(255, 255, 255), font=font)
    if canvas.height > max_height:
        scale = max_height / float(canvas.height)
        canvas = canvas.resize((max(28, int(canvas.width * scale)), max(28, int(canvas.height * scale))), Image.Resampling.LANCZOS)
    output = io.BytesIO()
    canvas.save(output, format="PNG")
    return output.getvalue(), True


def compute_thumb_diff(raw_a: bytes | None, raw_b: bytes | None) -> float | None:
    if not raw_a or not raw_b:
        return None
    try:
        a = Image.open(io.BytesIO(raw_a)).convert("RGB").resize((32, 18), Image.Resampling.BILINEAR).tobytes()
        b = Image.open(io.BytesIO(raw_b)).convert("RGB").resize((32, 18), Image.Resampling.BILINEAR).tobytes()
        return sum(abs(x - y) for x, y in zip(a, b)) / (len(a) * 255.0) * 100.0
    except (OSError, ValueError, binascii.Error, UnidentifiedImageError):
        return None


def normalize_gui_actions(args: dict) -> tuple[list[dict], str | None]:
    if not isinstance(args, dict):
        return [], "gui_act args phải là object/dict"
    raw = args.get("actions")
    if isinstance(raw, list):
        items = raw
    elif isinstance(raw, str):
        try:
            decoded = json.loads(raw)
        except (json.JSONDecodeError, TypeError, ValueError) as exc:
            return [], f"actions JSON không hợp lệ: {exc}"
        items = decoded if isinstance(decoded, list) else [decoded] if isinstance(decoded, dict) else []
        if not items:
            return [], "actions phải là list hoặc JSON object"
    elif isinstance(raw, dict):
        items = [raw]
    elif raw is None:
        items = [args]
    else:
        return [], "actions phải là list, JSON string hoặc object"

    raw_blocked = args.get("blocked_keys", [])
    blocked = {str(k).strip().lower() for k in raw_blocked if str(k).strip()} if isinstance(raw_blocked, (list, tuple, set)) else set()

    def _int_coord(v):
        if v is None:
            return 0
        if isinstance(v, (bool, list, dict)) or (isinstance(v, float) and not math.isfinite(v)):
            return None
        try:
            return int(v)
        except (TypeError, ValueError):
            return None

    result = []
    for item in items[:12]:
        if not isinstance(item, dict):
            return [], "mỗi action phải là object"
        action = dict(item)
        kind = str(action.get("type") or action.get("action") or "screenshot").strip().lower()
        if kind == "left_click":
            kind = "click"
        if kind not in ("screenshot", "click", "double_click", "triple_click", "move", "drag", "type", "key", "scroll", "wait", "scroll_stitch", "zoom"):
            return [], f"action không hỗ trợ: {kind}"
        action["type"] = kind
        action.pop("action", None)
        if kind == "scroll":
            raw_dy = action.get("dy", 0)
            raw_dx = action.get("dx", 0)
            if isinstance(raw_dy, bool) or (isinstance(raw_dy, float) and not math.isfinite(raw_dy)):
                return [], "scroll cần dy là số nguyên hữu hạn"
            if raw_dx is None:
                raw_dx = 0
            if isinstance(raw_dx, bool) or (isinstance(raw_dx, float) and not math.isfinite(raw_dx)):
                return [], "scroll cần dx là số nguyên hữu hạn"
            try:
                dy = int(raw_dy)
                dx = int(raw_dx)
            except (TypeError, ValueError):
                return [], "scroll cần dy/dx là số nguyên"
            if dy == 0 and dx == 0:
                return [], "scroll bị từ chối: dy == 0 và dx == 0"
            action["dy"] = dy
            action["dx"] = dx
        if kind in ("click", "double_click", "triple_click", "move", "drag", "scroll", "zoom"):
            x_raw = action.get("x", 0)
            y_raw = action.get("y", None)
            if isinstance(x_raw, (list, tuple)) and len(x_raw) == 2 and y_raw is None:
                x_raw, y_raw = x_raw[0], x_raw[1]
            if y_raw is None:
                y_raw = 0
            x = _int_coord(x_raw)
            y = _int_coord(y_raw)
            if x is None or y is None:
                return [], f"{'x' if x is None else 'y'} phải là số nguyên"
            action["x"], action["y"] = x, y
            if kind == "drag":
                action["to_x"] = _int_coord(action.get("to_x", action.get("end_x", x)))
                action["to_y"] = _int_coord(action.get("to_y", action.get("end_y", y)))
                if action["to_x"] is None or action["to_y"] is None:
                    return [], f"{'to_x' if action['to_x'] is None else 'to_y'} phải là số nguyên"
            if kind == "zoom":
                w = _int_coord(action.get("w"))
                h = _int_coord(action.get("h"))
                if w is None or h is None:
                    return [], f"{'w' if w is None else 'h'} phải là số nguyên"
                if w <= 0 or h <= 0:
                    return [], "zoom cần w > 0 và h > 0"
                action["w"], action["h"] = w, h
        if kind == "key":
            raw_keys = action.get("keys")
            if raw_keys is not None and not isinstance(raw_keys, list):
                return [], "key cần keys kiểu list (vd. ['ctrl', 's'])"
            keys = [str(k) for k in raw_keys if str(k).strip()] if isinstance(raw_keys, list) else []
            if not keys and action.get("key") is not None:
                keys = [str(action["key"])]
            action["keys"] = keys
            action.pop("key", None)
            for key in keys:
                if key.strip().lower() in blocked:
                    return [], f"phím bị chặn: {key}"
        result.append(action)
    return (result, None) if result else ([], "actions rỗng")


def _api_payload(action: dict) -> list[dict]:
    kind = action["type"]
    if kind == "triple_click":
        return [{"type": "click", "x": int(action.get("x", 0)), "y": int(action.get("y", 0)), "button": "left"},
                {"type": "key", "keys": ["ctrl", "a"]}]
    if kind in ("click", "double_click", "move"):
        payload = {"type": kind, "x": int(action.get("x", 0)), "y": int(action.get("y", 0))}
        if kind != "move":
            payload["button"] = str(action.get("button") or "left")
        return [payload]
    if kind == "drag":
        return [{"type": "drag", "x": int(action.get("x", 0)), "y": int(action.get("y", 0)),
                 "to_x": int(action.get("to_x", action.get("end_x", action.get("x", 0)))),
                 "to_y": int(action.get("to_y", action.get("end_y", action.get("y", 0))))}]
    if kind == "type":
        text = str(action.get("text", "")).replace("\r\n", "\n").replace("\r", "\n")
        if "\n" not in text:
            return [{"type": "type", "text": text}]
        out_payloads: list[dict] = []
        parts = text.split("\n")
        for idx, part in enumerate(parts):
            if part:
                out_payloads.append({"type": "type", "text": part})
            if idx < len(parts) - 1:
                out_payloads.append({"type": "key", "keys": ["enter"]})
        return out_payloads or [{"type": "key", "keys": ["enter"]}]
    if kind == "key":
        raw_keys = action.get("keys") or []
        norm_keys = [_GUI_API_KEY_ALIASES.get(str(k).strip().lower(), str(k)) for k in raw_keys if str(k).strip()]
        return [{"type": "key", "keys": norm_keys}]
    if kind == "scroll":
        return [{"type": "scroll", "x": int(action.get("x", 0)), "y": int(action.get("y", 0)), "dy": int(action["dy"])}]
    if kind == "wait":
        if action.get("seconds") is not None:
            sec = action.get("seconds")
        else:
            try:
                sec = float(action.get("ms", 350)) / 1000.0
            except (TypeError, ValueError):
                sec = 0.35
        try:
            sec = float(sec)
        except (TypeError, ValueError):
            sec = 0.35
        sec = max(0.05, min(sec, 20.0))
        return [{"type": "__local_wait__", "seconds": sec}]
    return []


def _api_script(payloads: list[dict], take_shot: bool, act_idx: int = 0) -> str:
    script = (
        "import hashlib,json,os,sys,time,urllib.request,urllib.error\n"
        "if not os.path.exists('/app/.gui_token'): raise SystemExit(2)\n"
        "tok=open('/app/.gui_token').read().strip()\n"
        "hdr={'Authorization':'Bearer '+tok,'Content-Type':'application/json'}\n"
        f"items=json.loads({json.dumps(payloads)!r})\n"
        f"act_idx={act_idx}\n"
        "for i,item in enumerate(items):\n"
        " label=item.pop('__label__','ACT['+str(act_idx)+']' if len(items)==1 else 'ACT['+str(act_idx)+'.'+str(i)+']')\n"
        " if item.get('type')=='__local_wait__':\n"
        "  time.sleep(item.get('seconds',0.35))\n"
        "  print(label+': wait '+str(item.get('seconds',0.35)))\n"
        " else:\n"
        "  if item.get('type')=='move': print(label+': HTTP 400: gui_api không hỗ trợ type=move'); sys.exit(1)\n"
        "  req=urllib.request.Request('http://gui.local:8000/v1/action',data=json.dumps(item).encode(),headers=hdr,method='POST')\n"
        "  try:\n"
        "   with urllib.request.urlopen(req,timeout=20) as r: print(label+':',r.read().decode('utf-8','replace')[:300])\n"
        "  except urllib.error.HTTPError as e:\n"
        "   body=e.read().decode('utf-8','replace')[:400]\n"
        "   print(label+': HTTP '+str(e.code)+': '+body)\n"
        "   sys.exit(1)\n"
        " time.sleep(0.08)\n"
        f"if {take_shot!r}:\n"
        " req=urllib.request.Request('http://gui.local:8000/v1/screenshot',headers={'Authorization':'Bearer '+tok})\n"
        " with urllib.request.urlopen(req,timeout=20) as r:\n"
        "  raw=r.read(); open('/tmp/gui_shot.png','wb').write(raw)\n"
        "  print('RAW_SHA='+hashlib.sha256(raw).hexdigest())\n"
    )
    return "python3 -c " + shlex.quote(script)


async def execute_gui(
    exec_fn: Callable[[str, int], Awaitable[tuple[int, str, str]]],
    upload_or_read_fn,
    backend: str,
    args: dict,
    state: GuiState,
    *,
    display: str = ":99",
    take_screenshot: bool = True,
) -> tuple[str, str | None, bool, bool]:
    args = dict(args)
    args["blocked_keys"] = list(dict.fromkeys(
        [str(k) for k in args.get("blocked_keys", []) if str(k).strip()]
        + [str(k) for k in state.blocked_keys if str(k).strip()]
    ))
    actions, error = normalize_gui_actions(args)
    if error:
        return error, None, False, False
    if backend not in ("gui_api", "x11"):
        return f"backend không hỗ trợ: {backend}", None, False, False
    if backend == "gui_api" and any(a["type"] == "scroll" and int(a.get("dy", 0)) == 0 and int(a.get("dx", 0)) != 0 for a in actions):
        return "gui_api không hỗ trợ scroll ngang dx; hãy drag thanh cuộn hoặc dùng phím mũi tên", None, False, False

    mutating = any(a["type"] in ("click", "double_click", "triple_click", "drag", "type", "key") for a in actions)
    pure_screenshot = all(a["type"] == "screenshot" for a in actions)
    outside_zoom_warn = ""
    _zoom = next((a for a in reversed(actions) if a["type"] == "zoom"), None)
    if _zoom:
        zx, zy, zw, zh = int(_zoom.get("x", 0)), int(_zoom.get("y", 0)), int(_zoom.get("w", 0)), int(_zoom.get("h", 0))
        for _a in actions:
            if _a["type"] in ("click", "double_click", "triple_click", "drag"):
                pts = [(int(_a.get("x", 0)), int(_a.get("y", 0)))]
                if _a["type"] == "drag":
                    pts.append((int(_a.get("to_x", pts[0][0])), int(_a.get("to_y", pts[0][1]))))
                for px, py in pts:
                    if px < zx or px >= zx + zw or py < zy or py >= zy + zh:
                        outside_zoom_warn = (
                            f"[Lưu ý: ảnh crop zoom ({zx},{zy},{zw},{zh}) không bao gồm điểm thao tác ({px},{py}); "
                            f"diff% vẫn tính trên toàn màn hình — chụp screenshot toàn khung nếu cần nhìn trực tiếp vùng đích]"
                        )
                        break
            if outside_zoom_warn:
                break
    outputs, frames = [], []
    ok = True
    capture_ok = False
    turn_click_xy: tuple[int, int] | None = None

    if backend == "gui_api" and all(a["type"] != "scroll_stitch" for a in actions):
        batched_items = []
        for idx, action in enumerate(actions):
            sub = _api_payload(action)
            for i, item in enumerate(sub):
                labeled = dict(item)
                if len(actions) > 1 and labeled.get("type") == "__local_wait__":
                    labeled["seconds"] = min(float(labeled.get("seconds", 0.35)), 1.0)
                labeled["__label__"] = f"ACT[{idx}]" if len(sub) == 1 else f"ACT[{idx}.{i}]"
                batched_items.append(labeled)
        want_shot = take_screenshot and any(a["type"] == "screenshot" or (not pure_screenshot) for a in actions)
        rc, out, err = await exec_fn(_api_script(batched_items, want_shot), min(90, 30 + 5 * len(batched_items)))
        if want_shot:
            capture_ok = rc == 0
        if rc == 0:
            outputs.append(out)
            if not pure_screenshot:
                for action in actions:
                    if action["type"] in ("click", "double_click", "triple_click", "move", "drag"):
                        tx, ty = (action.get("to_x"), action.get("to_y")) if action["type"] == "drag" else (None, None)
                        if tx is not None and ty is not None:
                            turn_click_xy = (int(tx), int(ty))
                        elif action.get("x") is not None and action.get("y") is not None:
                            turn_click_xy = (int(action["x"]), int(action["y"]))
        else:
            ok = False
            outputs.append(combine_out_err(out, err))
    else:
        for idx, action in enumerate(actions):
            if action["type"] == "scroll_stitch":
                for _ in range(max(1, min(int(action.get("max_scrolls", 3)), 4))):
                    scroll = {"type": "scroll", "x": int(action.get("x", 640)), "y": int(action.get("y", 360)),
                              "dy": int(action.get("dy", -8) or -8)}
                    if backend == "gui_api":
                        rc, out, err = await exec_fn(_api_script(_api_payload(scroll), True), 45)
                        read_path = "/tmp/gui_shot.png"
                    else:
                        dy = int(scroll["dy"])
                        btn = "4" if dy > 0 else "5"
                        cmd = f"DISPLAY={display} xdotool mousemove {scroll['x']} {scroll['y']} click --repeat {max(1, min(abs(dy), 10))} {btn} && sleep 0.15 && DISPLAY={display} import -window root /tmp/x11_shot.png"
                        rc, out, err = await exec_fn(cmd, 45)
                        read_path = "/tmp/x11_shot.png"
                    if rc == 0:
                        outputs.append(out)
                        result = upload_or_read_fn(read_path)
                        raw = await result if hasattr(result, "__await__") else result
                        if raw:
                            frames.append(raw)
                    else:
                        ok = False
                        outputs.append(combine_out_err(out, err))
                stitched, stitch_ok = stitch_scroll_frames(frames, 2160)
                if stitch_ok:
                    url = "data:image/png;base64," + base64.b64encode(stitched).decode("ascii")
                    return f"scroll_stitch OK ({len(frames)} khung)", url, True, ok
                return "scroll_stitch lỗi: không chụp được khung hình.", None, False, False

            if backend == "gui_api":
                is_last = idx == len(actions) - 1
                want_shot = take_screenshot and (action["type"] == "screenshot" or (is_last and not pure_screenshot))
                rc, out, err = await exec_fn(_api_script(_api_payload(action), want_shot, act_idx=idx), 45)
                if want_shot:
                    capture_ok = rc == 0
            else:
                kind = action["type"]
                cmd_items = []
                pre_error = None
                if kind in ("click", "double_click", "triple_click", "move"):
                    x, y = int(action.get("x", 0)), int(action.get("y", 0))
                    cmd_items.append(f"xdotool mousemove {x} {y}")
                    if kind in ("click", "double_click"):
                        btn = {"left": "1", "middle": "2", "right": "3"}.get(
                            str(action.get("button", "left")).strip().lower(), "1")
                        repeat = "--repeat 2 " if kind == "double_click" else ""
                        cmd_items.append(f"xdotool click {repeat}{btn}")
                    elif kind == "triple_click":
                        cmd_items.append("xdotool click 1 key ctrl+a")
                elif kind == "drag":
                    tx, ty = action.get("to_x"), action.get("to_y")
                    if tx is None or ty is None:
                        pre_error = "drag thiếu tọa độ đích hợp lệ (to_x, to_y)"
                    else:
                        x, y = int(action.get("x", 0)), int(action.get("y", 0))
                        cmd_items.append(f"xdotool mousemove {x} {y} mousedown 1")
                        cmd_items.append("sleep 0.08")
                        cmd_items.append(f"xdotool mousemove {int(tx)} {int(ty)}")
                        cmd_items.append("sleep 0.08")
                        cmd_items.append("xdotool mouseup 1")
                elif kind == "type":
                    raw_text = unicodedata.normalize("NFC", str(action.get("text", "")))
                    qtext = shlex.quote(raw_text)
                    if any(ord(c) > 127 for c in raw_text):
                        fb_cmd = _x11_unicode_fallback_cmd(raw_text, display)
                        cmd_items.append(
                            f"sh -c {shlex.quote(f'if command -v xclip >/dev/null 2>&1; then printf %s {qtext} | DISPLAY={display} xclip -selection clipboard && DISPLAY={display} xdotool key --clearmodifiers ctrl+v; elif command -v xsel >/dev/null 2>&1; then printf %s {qtext} | DISPLAY={display} xsel -b -i && DISPLAY={display} xdotool key --clearmodifiers ctrl+v; else {fb_cmd}; fi')}"
                        )
                    else:
                        cmd_items.append(f"xdotool type --delay 20 -- {qtext}")
                elif kind == "key":
                    keys = [_X11_KEY_ALIASES.get(str(k).strip().lower(), str(k)) for k in (action.get("keys") or []) if str(k).strip()]
                    if keys:
                        cmd_items.append("xdotool key -- " + shlex.quote("+".join(keys)))
                elif kind == "scroll":
                    dy = int(action.get("dy", 0))
                    dx = int(action.get("dx", 0))
                    cmd_items.append(f"xdotool mousemove {int(action.get('x', 0))} {int(action.get('y', 0))}")
                    if dy != 0:
                        btn = "4" if dy > 0 else "5"
                        cmd_items.append(f"xdotool click --repeat {max(1, min(abs(dy), 20))} {btn}")
                    if dx != 0:
                        btn_h = "7" if dx > 0 else "6"
                        cmd_items.append(f"xdotool click --repeat {max(1, min(abs(dx), 20))} {btn_h}")
                elif kind == "wait":
                    if action.get("seconds") is not None:
                        xsec = action.get("seconds")
                    else:
                        try:
                            xsec = float(action.get("ms", 350)) / 1000.0
                        except (TypeError, ValueError):
                            xsec = 0.35
                    try:
                        xsec = float(xsec)
                    except (TypeError, ValueError):
                        xsec = 0.35
                    cmd_items.append(f"sleep {max(0.05, min(xsec, 20.0))}")
                is_last = idx == len(actions) - 1
                if take_screenshot and is_last:
                    cmd_items.append("rm -f /tmp/x11_shot.png")
                    cmd_items.append("sleep 0.3")
                    cmd_items.append("import -window root /tmp/x11_shot.png")
                if pre_error:
                    rc, out, err = 1, "", pre_error
                else:
                    cmd = " && ".join(("DISPLAY=" + display + " " + c) if not c.startswith("sleep ") else c for c in cmd_items)
                    rc, out, err = await exec_fn(cmd or "true", 45)
                if take_screenshot and is_last:
                    capture_ok = rc == 0
            if rc == 0:
                outputs.append(out)
                if not pure_screenshot and action["type"] in ("click", "double_click", "triple_click", "move", "drag"):
                    tx, ty = (action.get("to_x"), action.get("to_y")) if action["type"] == "drag" else (None, None)
                    if tx is not None and ty is not None:
                        turn_click_xy = (int(tx), int(ty))
                    elif action.get("x") is not None and action.get("y") is not None:
                        turn_click_xy = (int(action["x"]), int(action["y"]))
            else:
                ok = False
                outputs.append(combine_out_err(out, err))

    raw = None
    if take_screenshot and capture_ok:
        read_path = "/tmp/gui_shot.png" if backend == "gui_api" else "/tmp/x11_shot.png"
        result = upload_or_read_fn(read_path)
        raw = await result if hasattr(result, "__await__") else result

    image_url = None
    native_size = shown_size = (0, 0)
    img_info = ""
    zoom_actions = [a for a in actions if a["type"] == "zoom"]
    zoom_action = zoom_actions[-1] if zoom_actions else None
    zoom_boxes: list[tuple[int, int, int, int]] = []
    zoom_error = ""
    if zoom_actions and raw:
        try:
            with Image.open(io.BytesIO(raw)) as source:
                source.load()
                image = source.convert("RGB")
                iw, ih = image.size
            rendered_crops: list[Image.Image] = []
            for za in zoom_actions[:3]:
                zx, zy = int(za["x"]), int(za["y"])
                zw, zh = int(za["w"]), int(za["h"])
                x0 = max(0, min(zx, iw))
                y0 = max(0, min(zy, ih))
                x1 = max(0, min(zx + zw, iw))
                y1 = max(0, min(zy + zh, ih))
                if x1 - x0 < 1 or y1 - y0 < 1:
                    zoom_error = f"zoom ngoài phạm vi ảnh: ({zx},{zy},{zw},{zh}) trên native={iw}x{ih}"
                    continue
                cropped = image.crop((x0, y0, x1, y1))
                cw0, ch0 = cropped.size
                target = 1280
                long_side = max(cw0, ch0)
                scale = min(4.0, target / float(long_side)) if long_side < target else 1.0
                cw = max(1, int(round(cw0 * scale)))
                ch = max(1, int(round(ch0 * scale)))
                if (cw, ch) != (cw0, ch0):
                    cropped = cropped.resize((cw, ch), Image.Resampling.LANCZOS)
                _draw_grid(cropped, origin=(x0, y0), src_size=(x1 - x0, y1 - y0))
                rendered_crops.append(cropped)
                zoom_boxes.append((x0, y0, x1 - x0, y1 - y0))
            if rendered_crops:
                if len(rendered_crops) == 1:
                    final_img = rendered_crops[0]
                else:
                    sep = 8
                    max_w = max(im.width for im in rendered_crops)
                    total_h = sum(im.height for im in rendered_crops) + sep * (len(rendered_crops) - 1)
                    final_img = Image.new("RGB", (max_w, total_h), (40, 40, 40))
                    y_off = 0
                    for im in rendered_crops:
                        final_img.paste(im, (0, y_off))
                        y_off += im.height + sep
                output = io.BytesIO()
                final_img.save(output, format="PNG")
                image_url = "data:image/png;base64," + base64.b64encode(output.getvalue()).decode("ascii")
                img_info = "ok"
                native_size = (iw, ih)
                shown_size = final_img.size
        except (OSError, ValueError, binascii.Error, UnidentifiedImageError) as exc:
            image_url = None
            zoom_error = f"không đọc được ảnh: {exc}"
    elif raw:
        try:
            with Image.open(io.BytesIO(raw)) as source:
                native_size = source.size
        except (OSError, ValueError, binascii.Error, UnidentifiedImageError):
            native_size = (0, 0)
        image_url, img_info, shown_size = read_image_data_url(raw, grid=True, click_xy=turn_click_xy)

    if zoom_action and not mutating:
        text = "\n".join(part for part in outputs if part).strip()
        if image_url and shown_size and native_size and zoom_boxes:
            box_str = ";".join(f"({bx},{by},{bw},{bh})" for bx, by, bw, bh in zoom_boxes)
            text += f"\nzoom={box_str} native={native_size[0]}x{native_size[1]} shown={shown_size[0]}x{shown_size[1]}"
        if zoom_error:
            text += f"\n[ảnh lỗi: {zoom_error}]"
        if take_screenshot and not raw:
            text += "\n(không chụp được ảnh mới)"
        if outside_zoom_warn:
            text += "\n" + outside_zoom_warn
        if zoom_error:
            ok = False
        return text or ("ok" if ok else "lỗi"), image_url, False, ok

    # For mixed zoom+mutating turns, validate full raw for sha/stuck tracking.
    if raw and zoom_action:
        try:
            with Image.open(io.BytesIO(raw)) as src:
                src.load()
                native_size = src.size
            valid_raw = raw
            read_error = False
        except (OSError, ValueError, binascii.Error, UnidentifiedImageError):
            valid_raw = None
            read_error = True
    elif raw:
        valid_raw = raw if image_url is not None else None
        read_error = bool(image_url is None)
    else:
        valid_raw = None
        read_error = False

    sha = hashlib.sha256(valid_raw).hexdigest() if valid_raw else ""
    previous_sha, previous_thumb = state.last_sha, state.last_thumb
    changed, status = False, ""

    def _wait_sec(a: dict) -> float:
        if a.get("type") != "wait":
            return 0.0
        try:
            return float(a["seconds"]) if a.get("seconds") is not None else float(a.get("ms", 0)) / 1000.0
        except (TypeError, ValueError):
            return 0.0

    long_wait_only = (not mutating) and (not pure_screenshot) and any(_wait_sec(a) >= 3.0 for a in actions)
    if sha:
        if native_size[0] > 0 and native_size[1] > 0:
            state.native_size = native_size
        was_seen = sha in state.seen_screens
        if not was_seen:
            state.seen_screens[sha] = len(state.seen_screens) + 1
        sid = state.seen_screens[sha]
        if sha == previous_sha:
            status = "KHÔNG đổi"
            if mutating and not pure_screenshot:
                state.stuck += 1
                state.wait_stuck = 0
                state.revisit_streak += 1
                if turn_click_xy is not None:
                    status += f" (ảnh giữ nguyên như lượt trước; click ({turn_click_xy[0]},{turn_click_xy[1]}) có thể đã miss - không lặp lại thao tác cũ)"
                else:
                    status += " (ảnh giữ nguyên như lượt trước - không lặp lại thao tác cũ)"
                if state.stuck >= 2 and not zoom_action:
                    image_url = None
            elif long_wait_only:
                state.wait_stuck += 1
                if state.wait_stuck >= 2:
                    state.stuck += 1
                    status += " (màn hình đứng yên dù đã chờ lâu — thử bấm F5/Ctrl+R tải lại hoặc thao tác khác thay vì tăng wait)"
        elif previous_sha and was_seen:
            status = f"quay lại S{sid}"
            changed = True
            state.wait_stuck = 0
            if mutating and not pure_screenshot:
                state.revisit_streak += 1
            if mutating or pure_screenshot:
                state.stuck = 0
        else:
            status = f"MÀN HÌNH: S{sid}"
            changed = True
            state.wait_stuck = 0
            if mutating or pure_screenshot:
                state.stuck = 0
                state.revisit_streak = 0
        state.last_sha, state.last_thumb = sha, valid_raw

    state.last_click_xy = turn_click_xy
    if mutating and ok:
        state.writes += 1

    diff = compute_thumb_diff(previous_thumb, valid_raw)
    has_click = any(a["type"] in ("click", "double_click", "triple_click") for a in actions)
    click_only = has_click and not any(a["type"] in ("type", "key", "drag") for a in actions)
    if click_only and diff is not None and diff < 0.25:
        state.low_diff_clicks += 1
    elif mutating:
        state.low_diff_clicks = 0
    text = "\n".join(part for part in outputs if part).strip()
    if status:
        text = (text + "\n" if text else "") + status
    if state.stuck:
        text += f"\nstuck={state.stuck}"
    if state.low_diff_clicks >= 2 and state.stuck < 2:
        text += (
            "\n[LƯU Ý CLICK TRƯỢT: diff < 0.25% liên tiếp — "
            "dùng gui_act(zoom) phóng to vùng nút/ô hoặc đổi sang Tab/Enter thay vì bấm lại gần tọa độ cũ.]"
        )
    if state.revisit_streak >= 4:
        text += (
            f"\n[Cảnh báo lặp màn hình: đã quay lại màn hình cũ {state.revisit_streak} lượt liên tiếp không có tiến triển mới — "
            "dùng phím mũi tên Down/Up duyệt từng dòng và pin_fact ngay sau khi đọc; nếu đã đủ dữ kiện hãy chốt kế hoạch và bấm duyệt/từ chối hoặc ghi output ngay]"
        )
    if diff is not None:
        text += f"\ndiff={diff:.2f}%"
    if zoom_action and image_url and shown_size and native_size and zoom_boxes:
        box_str = ";".join(f"({bx},{by},{bw},{bh})" for bx, by, bw, bh in zoom_boxes)
        text += f"\nzoom={box_str} native={native_size[0]}x{native_size[1]} shown={shown_size[0]}x{shown_size[1]}"
    else:
        nw, nh = native_size
        sw, sh = shown_size
        if nw and nh:
            text += f"\nnative={nw}x{nh}"
            if sw and sh and (sw, sh) != (nw, nh):
                text += f" shown={sw}x{sh}"
    if zoom_error:
        text += f"\n[ảnh lỗi: {zoom_error}]"
    elif read_error:
        text += f"\n[ảnh lỗi: {img_info}]"
    if take_screenshot and not raw:
        text += "\n(không chụp được ảnh mới)"
    if outside_zoom_warn:
        text += "\n" + outside_zoom_warn
    if zoom_error or read_error:
        ok = False
    return text or ("ok" if ok else "lỗi"), image_url, changed, ok
