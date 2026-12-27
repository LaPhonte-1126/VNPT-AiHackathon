"""GUI execution helpers used by the VNPT agent."""
from __future__ import annotations

import base64
import hashlib
import json
import shlex
from typing import Any

from harbor.environments.base import BaseEnvironment

from ..helper import (
    GUI_MAX_WAIT_SEC,
    _coord_int,
    _normalize_keys_arg,
    _normalize_x11_key,
    _parse_actions_arg,
    _safe_float,
    _strip_redundant_screenshots,
    _truncate,
    check_batch_surprise,
    stitch_scroll_frames,
)
from .png_grid import _compute_thumb, _decode_png_rgb


async def run_scroll_stitch(
    runner: Any,
    scroll_action: dict[str, Any],
    *,
    max_scrolls: int,
    raw_hash_out: list[str] | None = None,
    thumb_out: list[bytes] | None = None,
    frame_out: list[tuple[int, int, bytes]] | None = None,
    raw_bytes_out: list[bytes] | None = None,
    stitch_bytes_out: list[bytes] | None = None,
) -> tuple[str, str | None]:
    """Shared scroll-and-stitch capture loop for both X11 and gui_desktop."""
    frames_b: list[bytes] = []
    prev_raw_st: bytes | None = None
    last_hash_st: list[str] = []
    last_thumb_st: list[bytes] = []
    last_frame_st: list[tuple[int, int, bytes]] = []
    for sc_i in range(max_scrolls + 1):
        if sc_i > 0:
            await runner({"actions": [scroll_action, {"action": "wait", "type": "wait", "seconds": 0.35}], "take_screenshot": False})
        shot_raw_list: list[bytes] = []
        shot_hash_list: list[str] = []
        shot_thumb_list: list[bytes] = []
        shot_frame_list: list[tuple[int, int, bytes]] = []
        await runner(
            {"action": "screenshot", "take_screenshot": True},
            raw_hash_out=shot_hash_list,
            thumb_out=shot_thumb_list,
            frame_out=shot_frame_list,
            raw_bytes_out=shot_raw_list,
        )
        cur_b = shot_raw_list[-1] if shot_raw_list else None
        if not cur_b:
            break
        if prev_raw_st is not None:
            ab, _ = check_batch_surprise(prev_raw_st, cur_b, expect_nav=True)
            if ab:
                break
        frames_b.append(cur_b)
        prev_raw_st = cur_b
        if shot_hash_list:
            last_hash_st = [shot_hash_list[-1]]
        if shot_thumb_list:
            last_thumb_st = [shot_thumb_list[-1]]
        if shot_frame_list:
            last_frame_st = [shot_frame_list[-1]]
    stitched_b, sw, sh, sok = stitch_scroll_frames(frames_b)
    if frames_b:
        if raw_hash_out is not None:
            raw_hash_out.append(last_hash_st[-1] if last_hash_st else hashlib.sha256(frames_b[-1]).hexdigest()[:16])
        if thumb_out is not None:
            if last_thumb_st:
                thumb_out.append(last_thumb_st[-1])
            else:
                _dec = _decode_png_rgb(frames_b[-1])
                if _dec is not None:
                    _th = _compute_thumb(_dec[0], _dec[1], _dec[2])
                    if _th is not None:
                        thumb_out.append(_th)
        if frame_out is not None and last_frame_st:
            frame_out.append(last_frame_st[-1])
        if raw_bytes_out is not None:
            raw_bytes_out.append(frames_b[-1])
    if sok and stitched_b:
        if stitch_bytes_out is not None:
            stitch_bytes_out.append(stitched_b)
        st_url = "data:image/png;base64," + base64.b64encode(stitched_b).decode("ascii")
        return f"scroll_stitch OK ({len(frames_b)} khung ghép -> {sw}x{sh}, không lưới để đọc rõ chữ).", st_url
    return "scroll_stitch lỗi: không chụp được khung hình.", None


async def run_x11_gui(
    agent,
    env: BaseEnvironment,
    args: dict[str, Any],
    *,
    display: str = ":99",
    click_xy: tuple[int, int] | None = None,
    raw_hash_out: list[str] | None = None,
    thumb_out: list[bytes] | None = None,
    prev_frame: tuple[int, int, bytes] | None = None,
    frame_out: list[tuple[int, int, bytes]] | None = None,
    roi_diff_out: list[float] | None = None,
    roi_stats_out: list[tuple[float, float]] | None = None,
    struct_info_out: list[dict[str, str]] | None = None,
    overlay_ms_out: list[float] | None = None,
    raw_bytes_out: list[bytes] | None = None,
    grid_bytes_out: list[bytes] | None = None,
    stitch_bytes_out: list[bytes] | None = None,
) -> tuple[str, str | None]:
    seq = _parse_actions_arg(args.get("actions")) or [args]
    if len(seq) == 1 and str(seq[0].get("action") or seq[0].get("type") or "").strip().lower() == "scroll_stitch":
        max_scrolls = max(1, min(_coord_int(seq[0].get("max_scrolls"), 3), 4))
        raw_sdir = str(seq[0].get("scroll_dir") or "").strip().lower()
        raw_dy = seq[0].get("dy")
        if raw_sdir in ("up", "down"):
            sdir_st = raw_sdir
            default_clicks = abs(_coord_int(raw_dy, 8)) or 8
            clicks_st = _coord_int(seq[0].get("scroll_clicks"), default_clicks) or default_clicks
        else:
            dy_st = _coord_int(raw_dy, -8) or -8
            sdir_st = "up" if dy_st > 0 else "down"
            clicks_st = _coord_int(seq[0].get("scroll_clicks"), abs(dy_st)) or abs(dy_st)
        scroll_act = {
            "action": "scroll",
            "x": _coord_int(seq[0].get("x"), 640),
            "y": _coord_int(seq[0].get("y"), 360),
            "scroll_dir": sdir_st,
            "scroll_clicks": max(1, min(abs(clicks_st), 10)),
        }
        return await agent._run_scroll_stitch(
            lambda a, **kw: run_x11_gui(agent, env, a, display=display, **kw),
            scroll_act,
            max_scrolls=max_scrolls,
            raw_hash_out=raw_hash_out,
            thumb_out=thumb_out,
            frame_out=frame_out,
            raw_bytes_out=raw_bytes_out,
            stitch_bytes_out=stitch_bytes_out,
        )

    take_shot = bool(args.get("take_screenshot", True))
    seq = _strip_redundant_screenshots(seq, take_shot)
    disp = display.strip() if isinstance(display, str) and display.strip() else ":99"
    cmds = [f"export DISPLAY={shlex.quote(disp)}"]
    need_shot = take_shot
    for i, item in enumerate(seq):
        action = str(item.get("action") or item.get("type") or "screenshot")
        if action == "screenshot":
            need_shot = True
            continue
        if action == "click":
            cmds.append(f"xdotool mousemove {_coord_int(item.get('x'), 0)} {_coord_int(item.get('y'), 0)} click 1")
        elif action == "double_click":
            cmds.append(f"xdotool mousemove {_coord_int(item.get('x'), 0)} {_coord_int(item.get('y'), 0)} click --repeat 2 1")
        elif action == "triple_click":
            cmds.append(f"xdotool mousemove {_coord_int(item.get('x'), 0)} {_coord_int(item.get('y'), 0)} click 1 key ctrl+a")
        elif action == "move":
            cmds.append(f"xdotool mousemove {_coord_int(item.get('x'), 0)} {_coord_int(item.get('y'), 0)}")
        elif action == "type":
            cmds.append(f"xdotool type --delay 20 -- {shlex.quote(str(item.get('text', '')))}")
        elif action == "key":
            cmds.append(f"xdotool key -- {shlex.quote(_normalize_x11_key(item))}")
        elif action == "scroll":
            sdir = item.get("scroll_dir")
            dy_raw = item.get("dy")
            if not sdir and dy_raw is not None:
                dy_int = _coord_int(dy_raw, -3)
                btn = "4" if dy_int > 0 else "5"
                n = max(1, min(abs(dy_int) or 3, 20))
            else:
                btn = "4" if sdir == "up" else "5"
                n = max(1, min(_coord_int(item.get("scroll_clicks"), 3), 20))
            if item.get("x") is not None and item.get("y") is not None:
                cmds.append(f"xdotool mousemove {_coord_int(item.get('x'), 0)} {_coord_int(item.get('y'), 0)}")
            cmds.append(f"xdotool click --repeat {n} {btn}")
        elif action == "wait":
            cmds.append(f"sleep {max(0.05, min(_safe_float(item.get('seconds'), 0.35), GUI_MAX_WAIT_SEC))}")
        if i + 1 < len(seq):
            cmds.append("sleep 0.08")
    if need_shot:
        cmds.append(
            "sleep 0.15 && import -window root /tmp/x11_shot.png && "
            "sha256sum /tmp/x11_shot.png | awk '{print \"RAW_SHA=\"$1}' && "
            "WID=$(xdotool getactivewindow 2>/dev/null || xdotool getwindowfocus 2>/dev/null || true) && "
            "echo \"WIN_ID=$WID\" && "
            "echo \"WIN_NAME=$([ -n \"$WID\" ] && xdotool getwindowname \"$WID\" 2>/dev/null || true)\" && "
            "echo \"WIN_GEOM=$([ -n \"$WID\" ] && xdotool getwindowgeometry --shell \"$WID\" 2>/dev/null | tr '\\n' ' ' || true)\" && "
            "echo \"WIN_COUNT=$(xprop -root _NET_CLIENT_LIST 2>/dev/null | awk -F'#' '{print $2}' | tr ',' '\\n' | grep -c '0x' || true)\" && "
            "echo SHOT_OK"
        )
    rc, out, err = await agent._exec(env, " && ".join(cmds), timeout_sec=min(45, 25 + 3 * len(seq)))
    if rc != 0:
        return f"x11_gui lỗi (rc={rc}): {(out + err)[:1500]}", None
    struct_info: dict[str, str] = {}
    for ln in out.splitlines():
        if raw_hash_out is not None and ln.startswith("RAW_SHA="):
            raw_hash_out.append(ln.split("=", 1)[1].strip())
        elif ln.startswith("WIN_ID="):
            val = ln.split("=", 1)[1].strip()
            if val:
                struct_info["window_id"] = val
        elif ln.startswith("WIN_NAME="):
            val = ln.split("=", 1)[1].strip()
            if val:
                struct_info["window_name"] = val
        elif ln.startswith("WIN_GEOM="):
            val = ln.split("=", 1)[1].strip()
            if val:
                struct_info["geometry"] = val
        elif ln.startswith("WIN_COUNT="):
            val = ln.split("=", 1)[1].strip()
            if val and val != "0":
                struct_info["window_count"] = val
    if struct_info_out is not None and struct_info:
        struct_info_out.append(struct_info)
    data_url = None
    if "SHOT_OK" in out:
        data_url, info = await agent._overlay_grid_and_read(
            env,
            "/tmp/x11_shot.png",
            "/tmp/x11_shot_grid.png",
            click_xy=click_xy,
            max_dim=1280,
            thumb_out=thumb_out,
            prev_frame=prev_frame,
            frame_out=frame_out,
            roi_diff_out=roi_diff_out,
            roi_stats_out=roi_stats_out,
            overlay_ms_out=overlay_ms_out,
            raw_bytes_out=raw_bytes_out,
            grid_bytes_out=grid_bytes_out,
        )
        out = f"{out.strip()}\n{info}"
    return _truncate(out.strip() or "(x11_gui ok)", 1500), data_url

def gui_desktop_payload(item: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        raw_action = str(item.get("action") or item.get("type") or "screenshot").strip().lower()
        action_alias = {
            "left_click": ("click", "left"),
            "right_click": ("click", "right"),
            "middle_click": ("click", "middle"),
            "doubleclick": ("double_click", None),
        }
        if raw_action == "triple_click":
            return "click", {
                "type": "click",
                "x": _coord_int(item.get("x"), 0),
                "y": _coord_int(item.get("y"), 0),
                "button": "left",
            }
        if raw_action in action_alias:
            action, alias_btn = action_alias[raw_action]
        else:
            action, alias_btn = raw_action, None
        payload: dict[str, Any] = {"type": action}
        if action in ("click", "double_click", "move"):
            payload["x"] = _coord_int(item.get("x"), 0)
            payload["y"] = _coord_int(item.get("y"), 0)
            if action != "move":
                btn = item.get("button") or alias_btn
                if btn:
                    payload["button"] = btn
        elif action == "drag":
            to_x_raw = item.get("to_x") if item.get("to_x") is not None else item.get("end_x")
            to_y_raw = item.get("to_y") if item.get("to_y") is not None else item.get("end_y")
            payload.update({
                "x": _coord_int(item.get("x"), 0),
                "y": _coord_int(item.get("y"), 0),
                "to_x": _coord_int(to_x_raw, 0),
                "to_y": _coord_int(to_y_raw, 0),
            })
        elif action == "type":
            payload["text"] = str(item.get("text", ""))
        elif action == "key":
            raw_keys = item.get("keys")
            src = raw_keys if (raw_keys is not None and raw_keys != [] and raw_keys != "") else item.get("key")
            parts = _normalize_keys_arg(src)
            payload["keys"] = [p.lower() if len(p) > 1 else p for p in parts]
        elif action == "scroll":
            dy_val = max(-10, min(10, _coord_int(item.get("dy"), -3)))
            payload.update({
                "x": _coord_int(item.get("x"), 640),
                "y": _coord_int(item.get("y"), 360),
                "dy": dy_val if dy_val != 0 else -3,
            })
        elif action == "wait":
            secs_raw = item.get("seconds")
            if secs_raw is None and item.get("ms") is not None:
                secs_raw = _safe_float(item.get("ms"), 350.0) / 1000.0
            payload["seconds"] = max(0.05, min(_safe_float(secs_raw, 0.35), GUI_MAX_WAIT_SEC))
        return action, payload

def gui_desktop_payloads(item: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
        raw_action = str(item.get("action") or item.get("type") or "screenshot").strip().lower()
        if raw_action == "triple_click":
            return [
                (
                    "click",
                    {
                        "type": "click",
                        "x": _coord_int(item.get("x"), 0),
                        "y": _coord_int(item.get("y"), 0),
                        "button": "left",
                    },
                ),
                ("key", {"type": "key", "keys": ["ctrl", "a"]}),
            ]
        return [gui_desktop_payload(item)]

def normalize_gui_args(args: dict[str, Any]) -> dict[str, Any]:
        """Coerce common LLM argument slips (JSON-string actions, 'alt+Left' keys, string bool take_screenshot)."""
        out = dict(args)
        parsed_actions = _parse_actions_arg(out.get("actions"))
        if parsed_actions is not None:
            norm_actions: list[dict[str, Any]] = []
            for item in parsed_actions:
                ni = dict(item)
                if "keys" in ni and ni["keys"] is not None:
                    nk = _normalize_keys_arg(ni["keys"])
                    if nk:
                        ni["keys"] = nk
                norm_actions.append(ni)
            out["actions"] = norm_actions
        if "keys" in out and out["keys"] is not None:
            nk_top = _normalize_keys_arg(out["keys"])
            if nk_top:
                out["keys"] = nk_top
        raw_ts = out.get("take_screenshot")
        if isinstance(raw_ts, str):
            out["take_screenshot"] = raw_ts.strip().lower() not in ("false", "0", "no", "")
        return out

async def run_gui_desktop(
    agent,
    env: BaseEnvironment,
    args: dict[str, Any],
    *,
    click_xy: tuple[int, int] | None = None,
    raw_hash_out: list[str] | None = None,
    thumb_out: list[bytes] | None = None,
    prev_frame: tuple[int, int, bytes] | None = None,
    prev_raw_png: bytes | None = None,
    frame_out: list[tuple[int, int, bytes]] | None = None,
    roi_diff_out: list[float] | None = None,
    roi_stats_out: list[tuple[float, float]] | None = None,
    overlay_ms_out: list[float] | None = None,
    raw_bytes_out: list[bytes] | None = None,
    grid_bytes_out: list[bytes] | None = None,
    stitch_bytes_out: list[bytes] | None = None,
) -> tuple[str, str | None]:
    """Override gui_desktop to match strict gui.local:8000 schema and support batch `actions`."""
    seq = _parse_actions_arg(args.get("actions")) or [args]
    if len(seq) == 1 and str(seq[0].get("type") or seq[0].get("action") or "").strip().lower() == "scroll_stitch":
        max_scrolls = max(1, min(_coord_int(seq[0].get("max_scrolls"), 3), 4))
        dy_st = max(-10, min(10, _coord_int(seq[0].get("dy"), -8) or -8))
        scroll_act = {
            "type": "scroll",
            "x": _coord_int(seq[0].get("x"), 640),
            "y": _coord_int(seq[0].get("y"), 360),
            "dy": dy_st,
        }
        return await agent._run_scroll_stitch(
            lambda a, **kw: run_gui_desktop(agent, env, a, **kw),
            scroll_act,
            max_scrolls=max_scrolls,
            raw_hash_out=raw_hash_out,
            thumb_out=thumb_out,
            frame_out=frame_out,
            raw_bytes_out=raw_bytes_out,
            stitch_bytes_out=stitch_bytes_out,
        )

    take_shot = bool(args.get("take_screenshot", True))
    seq = _strip_redundant_screenshots(seq, take_shot)
    payloads: list[tuple[str, dict[str, Any]]] = []
    for item in seq:
        payloads.extend(gui_desktop_payloads(item))
    non_shot_payloads = [p for act, p in payloads if act != "screenshot"]
    need_shot = take_shot or any(act == "screenshot" for act, _ in payloads)

    chk_indices: set[int] = set()
    if len(non_shot_payloads) >= 3:
        for idx_p, pl_p in enumerate(non_shot_payloads[:-1]):
            t_cur = str(pl_p.get("type") or "").lower()
            nxt_types = {str(x.get("type") or "").lower() for x in non_shot_payloads[idx_p + 1 :]}
            is_trigger = t_cur in ("click", "double_click") or (
                t_cur == "key" and any(str(k).lower() in ("enter", "return") for k in (pl_p.get("keys") or []))
            )
            if is_trigger and ("type" in nxt_types or "click" in nxt_types):
                chk_indices.add(idx_p)

    def _build_gui_py(items_list: list[dict[str, Any]], want_shot: bool) -> str:
        return (
            "import hashlib, json, os, time, urllib.error, urllib.request\n"
            "if not os.path.exists('/app/.gui_token'):\n"
            "  print('NO_GUI_TOKEN: Môi trường này không có dịch vụ gui.local:8000 (/app/.gui_token không tồn tại). Hãy dùng run_bash/HTTP API hoặc x11_gui nếu có DISPLAY=:99.')\n"
            "  raise SystemExit(2)\n"
            "tok = open('/app/.gui_token').read().strip()\n"
            "hdr = {'Authorization': 'Bearer ' + tok, 'Content-Type': 'application/json'}\n"
            f"items = {json.dumps(items_list)!r}\n"
            "for i, pl in enumerate(json.loads(items)):\n"
            "  req = urllib.request.Request('http://gui.local:8000/v1/action', data=json.dumps(pl).encode(), headers=hdr, method='POST')\n"
            "  try:\n"
            "    with urllib.request.urlopen(req, timeout=20) as r:\n"
            "      print(f'ACT[{i}]:', r.read().decode('utf-8', 'replace')[:300])\n"
            "  except urllib.error.HTTPError as he:\n"
            "    print(f'ACT_HTTP_ERR[{i}]:', he.code, he.read().decode('utf-8', 'replace')[:400])\n"
            "    raise SystemExit(1)\n"
            "  time.sleep(0.08)\n"
            f"if {want_shot!r}:\n"
            "  req2 = urllib.request.Request('http://gui.local:8000/v1/screenshot', headers={'Authorization': 'Bearer ' + tok})\n"
            "  with urllib.request.urlopen(req2, timeout=20) as r2:\n"
            "    raw_bytes = r2.read()\n"
            "    open('/tmp/gui_shot.png', 'wb').write(raw_bytes)\n"
            "    print('RAW_SHA=' + hashlib.sha256(raw_bytes).hexdigest())\n"
            "  print('SHOT_OK')\n"
        )

    def _capture_sha(text: str) -> None:
        if raw_hash_out is not None:
            for ln in text.splitlines():
                if ln.startswith("RAW_SHA="):
                    raw_hash_out.append(ln.split("=", 1)[1].strip())
                    break

    if chk_indices:
        prev_chk_png: bytes | None = (
            bytes(prev_raw_png)
            if isinstance(prev_raw_png, (bytes, bytearray))
            else (bytes(prev_frame) if isinstance(prev_frame, (bytes, bytearray)) else None)
        )
        total_pl = len(non_shot_payloads)
        start_i = 0
        while start_i < total_pl:
            end_i = start_i
            while end_i < total_pl - 1 and end_i not in chk_indices:
                end_i += 1
            sub_items = non_shot_payloads[start_i : end_i + 1]
            sub_need_shot = (end_i == total_pl - 1 and need_shot) or (end_i in chk_indices)
            rc_s, out_s, err_s = await agent._exec(env, f"python3 -c {shlex.quote(_build_gui_py(sub_items, sub_need_shot))}", timeout_sec=min(45, 20 + 3 * len(sub_items)))
            if rc_s != 0:
                return f"gui_desktop lỗi tại {start_i + 1}/{total_pl} (rc={rc_s}): {(out_s + err_s)[:1500]}", None
            if end_i in chk_indices and "SHOT_OK" in out_s:
                cur_url_raw, _ = await agent._read_image_data_url(env, "/tmp/gui_shot.png", max_dim=1280)
                cur_png = (
                    base64.b64decode(cur_url_raw[len("data:image/png;base64,") :])
                    if cur_url_raw and cur_url_raw.startswith("data:image/png;base64,")
                    else None
                )
                if prev_chk_png and cur_png:
                    trig_pl = non_shot_payloads[end_i]
                    trig_act = str(trig_pl.get("type") or "action").lower()
                    trig_xy = (
                        (_coord_int(trig_pl.get("x"), 0), _coord_int(trig_pl.get("y"), 0))
                        if trig_pl.get("x") is not None and trig_pl.get("y") is not None
                        else None
                    )
                    nxt_has_type = any(str(x.get("type") or "").lower() == "type" for x in non_shot_payloads[end_i + 1 :])
                    nxt_is_direct_type = (
                        end_i + 1 < total_pl
                        and str(non_shot_payloads[end_i + 1].get("type") or "").lower() == "type"
                    )
                    is_first_click = end_i == 0 and trig_act in ("click", "double_click")
                    prev_was_url_nav = False
                    if end_i > 0:
                        prev_pl = non_shot_payloads[end_i - 1]
                        prev_t = str(prev_pl.get("type") or "").lower()
                        if prev_t == "key":
                            pks = {str(k).lower() for k in (prev_pl.get("keys") or [])}
                            prev_was_url_nav = bool(
                                (("ctrl" in pks or "control" in pks) and "l" in pks)
                                or ("alt" in pks and "d" in pks)
                                or "f6" in pks
                            )
                        elif prev_t == "type" and trig_act == "key" and any(
                            str(k).lower() in ("enter", "return") for k in (trig_pl.get("keys") or [])
                        ):
                            ptxt = str(prev_pl.get("text") or "").lower()
                            prev_was_url_nav = any(tok in ptxt for tok in ("://", "localhost", ".local"))
                    expect_nav = (not nxt_is_direct_type) and (is_first_click or prev_was_url_nav or not nxt_has_type)
                    ab, ab_reason = check_batch_surprise(prev_chk_png, cur_png, trig_xy, expect_nav=expect_nav)
                    if ab:
                        cur_raw_l: list[bytes] = []
                        cur_url, cur_info = await agent._overlay_grid_and_read(
                            env, "/tmp/gui_shot.png", "/tmp/gui_shot_grid.png", click_xy=click_xy, max_dim=1280,
                            thumb_out=thumb_out, prev_frame=prev_frame, frame_out=frame_out,
                            roi_diff_out=roi_diff_out, roi_stats_out=roi_stats_out,
                            overlay_ms_out=overlay_ms_out, raw_bytes_out=cur_raw_l, grid_bytes_out=grid_bytes_out,
                        )
                        aborted_msg = f"DỪNG ở {end_i + 1}/{total_pl}: bất thường sau `{trig_act}` ({ab_reason}) — dừng để tránh gõ mù."
                        if raw_bytes_out is not None and (cur_raw_l or cur_png):
                            raw_bytes_out.append(cur_raw_l[-1] if cur_raw_l else cur_png)
                        _capture_sha(out_s)
                        return (aborted_msg + "\n" + cur_info).strip(), cur_url
                prev_chk_png = cur_png
            if end_i == total_pl - 1:
                _capture_sha(out_s)
                if need_shot and "SHOT_OK" in out_s:
                    data_url, shot_info = await agent._overlay_grid_and_read(
                        env, "/tmp/gui_shot.png", "/tmp/gui_shot_grid.png", click_xy=click_xy, max_dim=1280,
                        thumb_out=thumb_out, prev_frame=prev_frame, frame_out=frame_out,
                        roi_diff_out=roi_diff_out, roi_stats_out=roi_stats_out,
                        overlay_ms_out=overlay_ms_out, raw_bytes_out=raw_bytes_out, grid_bytes_out=grid_bytes_out,
                    )
                    return f"EXEC {total_pl}/{total_pl} ok\n{shot_info}", data_url
                return f"EXEC {total_pl}/{total_pl} ok", None
            start_i = end_i + 1
    rc, out, err = await agent._exec(env, f"python3 -c {shlex.quote(_build_gui_py(non_shot_payloads, need_shot))}", timeout_sec=min(55, 30 + 3 * len(non_shot_payloads)))
    if rc != 0:
        return f"gui_desktop lỗi (rc={rc}): {(out + err)[:1500]}", None
    _capture_sha(out)
    data_url = None
    if need_shot and "SHOT_OK" in out:
        data_url, shot_info = await agent._overlay_grid_and_read(
            env,
            "/tmp/gui_shot.png",
            "/tmp/gui_shot_grid.png",
            click_xy=click_xy,
            max_dim=1280,
            thumb_out=thumb_out,
            prev_frame=prev_frame,
            frame_out=frame_out,
            roi_diff_out=roi_diff_out,
            roi_stats_out=roi_stats_out,
            overlay_ms_out=overlay_ms_out,
            raw_bytes_out=raw_bytes_out,
            grid_bytes_out=grid_bytes_out,
        )
        out = (out.strip() + "\n" + shot_info).strip()
    return out.strip() or "(gui_desktop ok)", data_url
