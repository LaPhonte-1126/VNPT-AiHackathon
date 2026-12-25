"""Shared GUI normalization, sequence classification, and opt-in trace helpers.

Extracted from `agent.py` so `gui_desktop` and `x11_gui` share one clean, testable contract.
"""
from __future__ import annotations

import json
import os
import pathlib
import re
from typing import Any

_NAV_KEYS = {
    "pagedown", "page_down", "pgdn", "next",
    "pageup", "page_up", "pgup", "prior",
    "home", "end", "down", "up",
}

_GUI_KEY_ALIASES: dict[str, str] = {
    "next": "pagedown", "page_down": "pagedown", "pgdn": "pagedown",
    "prior": "pageup", "page_up": "pageup", "pgup": "pageup",
    "escape": "esc", "return": "enter", "kp_enter": "enter",
    "backspace": "backspace", "delete": "delete", "del": "delete",
    "control": "ctrl", "control_l": "ctrl", "control_r": "ctrl",
    "alt_l": "alt", "alt_r": "alt", "shift_l": "shift", "shift_r": "shift",
    "super_l": "super", "super_r": "super", "meta": "super",
    "minus": "-", "plus": "=", "equal": "=", "equals": "=",
}

_X11_KEY_ALIASES: dict[str, str] = {
    "enter": "Return", "return": "Return", "kp_enter": "Return",
    "esc": "Escape", "escape": "Escape", "tab": "Tab", "space": "space",
    "backspace": "BackSpace", "delete": "Delete", "del": "Delete",
    "pagedown": "Page_Down", "page_down": "Page_Down", "pgdn": "Page_Down",
    "pageup": "Page_Up", "page_up": "Page_Up", "pgup": "Page_Up",
    "home": "Home", "end": "End", "up": "Up", "down": "Down",
    "left": "Left", "right": "Right",
    "ctrl": "ctrl", "control": "ctrl", "control_l": "ctrl", "control_r": "ctrl",
    "alt": "alt", "alt_l": "alt", "alt_r": "alt",
    "shift": "shift", "shift_l": "shift", "shift_r": "shift",
    "super": "super", "meta": "super",
}


def _coord_int(value: Any, default: int = 0) -> int:
    if value is None:
        return default
    try:
        return int(round(float(value)))
    except (TypeError, ValueError):
        return default


def _safe_float(value: Any, default: float) -> float:
    if value is None:
        return default
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _parse_actions_arg(raw_actions: Any) -> list[dict[str, Any]] | None:
    """Parse `actions` from list, dict, or JSON string ('[...]' / '{...}') into a list of dicts."""
    parsed = raw_actions
    if isinstance(raw_actions, str):
        s = raw_actions.strip()
        if not s.startswith(("[", "{")):
            return None
        try:
            parsed = json.loads(s)
        except ValueError:
            return None
    if isinstance(parsed, dict):
        return [parsed]
    if isinstance(parsed, list):
        items = [a for a in parsed if isinstance(a, dict)]
        return items if items else None
    return None


def coerce_gui_actions(raw_actions: Any) -> tuple[list[dict[str, Any]] | None, str | None]:
    """Coerce `actions` (list, dict, or JSON string) safely to a list of action dicts.

    Returns `(actions_list, error_message)`. When `raw_actions` is None, returns `(None, None)`.
    """
    if raw_actions is None:
        return None, None
    parsed = raw_actions
    if isinstance(raw_actions, str):
        s = raw_actions.strip()
        if not s:
            return None, "Lỗi `actions`: chuỗi rỗng; cần truyền JSON array các object thao tác."
        if not s.startswith(("[", "{")):
            return None, "Lỗi `actions`: chuỗi JSON phải bắt đầu bằng `[` hoặc `{`."
        try:
            parsed = json.loads(s)
        except ValueError as exc:
            return None, f"Lỗi `actions`: không parse được JSON ({exc})."
    if isinstance(parsed, dict):
        return [parsed], None
    if isinstance(parsed, list):
        items = [a for a in parsed if isinstance(a, dict)]
        if not items:
            return None, "Lỗi `actions`: danh sách rỗng hoặc không chứa object thao tác hợp lệ."
        if len(items) != len(parsed):
            return None, "Lỗi `actions`: mọi phần tử trong danh sách phải là object (dict)."
        return items, None
    return None, f"Lỗi `actions`: kiểu dữ liệu không hỗ trợ ({type(raw_actions).__name__}); cần list[dict] hoặc chuỗi JSON."


def _normalize_keys_arg(raw_keys: Any, *, key_alias: dict[str, str] | None = None) -> list[str]:
    """Split string/list key specs like 'alt+Left' or ['ctrl+shift+r'] and normalize aliases."""
    if isinstance(raw_keys, list):
        raw_parts: list[str] = []
        for k in raw_keys:
            ks = str(k).strip()
            if not ks:
                continue
            if "+" in ks and len(ks) > 1:
                raw_parts.extend(p.strip() for p in ks.split("+") if p.strip())
            else:
                raw_parts.append(ks)
    else:
        ks = str(raw_keys or "").strip()
        if not ks:
            return []
        raw_parts = [p.strip() for p in ks.split("+") if p.strip()] if ("+" in ks and len(ks) > 1) else [ks]
    aliases = _GUI_KEY_ALIASES if key_alias is None else key_alias
    return [aliases.get(p.lower(), p) for p in raw_parts]


def _extract_key_tokens(item: dict[str, Any]) -> list[str]:
    raw_keys = item.get("keys")
    src = raw_keys if (raw_keys is not None and raw_keys != [] and raw_keys != "") else item.get("key")
    if isinstance(src, str) and " " in src.strip() and "+" not in src:
        return [p.strip().lower() for p in re.split(r"\s+", src.strip()) if p.strip()]
    return [t.lower() for t in _normalize_keys_arg(src)]


def _normalize_x11_key(item: dict[str, Any]) -> str:
    raw_keys = item.get("keys")
    src = raw_keys if (raw_keys is not None and raw_keys != [] and raw_keys != "") else (item.get("key") or "Return")
    mapped = _normalize_keys_arg(src, key_alias=_X11_KEY_ALIASES)
    return "+".join(mapped) if mapped else "Return"


_URL_LIKE_RE = re.compile(
    r"(?:://|\blocalhost\b|\b[a-z0-9-]+\.local\b|\b[a-z0-9.-]+:\d{2,5}/)",
    re.IGNORECASE,
)


def _is_url_like_text(text: str) -> bool:
    """True when typed text looks like a URL, host, localhost, or *.local address."""
    return bool(text and _URL_LIKE_RE.search(text))


def _is_find_shortcut(toks: set[str]) -> bool:
    return ("ctrl" in toks or "control" in toks) and "f" in toks


def _is_url_bar_shortcut(toks: set[str]) -> bool:
    return (
        (("ctrl" in toks or "control" in toks) and "l" in toks)
        or ("alt" in toks and "d" in toks)
        or "f6" in toks
    )


def has_gui_text_input(seq: list[dict[str, Any]]) -> bool:
    """True when a GUI sequence types non-URL text outside find (Ctrl+F) and URL (Ctrl+L/Alt+D/F6) bars."""
    in_find = False
    in_url_bar = False
    for item in seq:
        if not isinstance(item, dict):
            continue
        act = str(item.get("type") or item.get("action") or "").strip().lower()
        if act == "key":
            toks = set(_extract_key_tokens(item))
            if _is_find_shortcut(toks):
                in_find, in_url_bar = True, False
            elif _is_url_bar_shortcut(toks):
                in_url_bar, in_find = True, False
            elif "escape" in toks or "esc" in toks or "return" in toks or "enter" in toks:
                in_find = in_url_bar = False
        elif act == "type":
            if in_find or in_url_bar or _is_url_like_text(str(item.get("text") or "")):
                continue
            return True
        elif act in ("click", "double_click", "triple_click"):
            in_find = in_url_bar = False
    return False


def is_gui_submit_like(seq: list[dict[str, Any]], *, prev_had_type: bool = False) -> bool:
    """True when a GUI sequence submits/saves (Ctrl+S, Enter outside find/URL bar & non-URL type, or non-URL/non-search type followed by a click)."""
    has_type = prev_had_type
    clicked_after_type = False
    in_find = False
    in_url_bar = False
    last_type_was_url = False
    for item in seq:
        if not isinstance(item, dict):
            continue
        act = str(item.get("type") or item.get("action") or "").strip().lower()
        if act == "key":
            toks = set(_extract_key_tokens(item))
            if _is_find_shortcut(toks):
                in_find, in_url_bar = True, False
            elif _is_url_bar_shortcut(toks):
                in_url_bar, in_find = True, False
            elif "escape" in toks or "esc" in toks:
                in_find = in_url_bar = False
                last_type_was_url = False
            elif ("ctrl" in toks or "control" in toks) and "s" in toks:
                return True
            elif "enter" in toks or "return" in toks:
                if in_find or in_url_bar or last_type_was_url:
                    in_find = in_url_bar = False
                    last_type_was_url = False
                    continue
                return True
        elif act == "type":
            txt = str(item.get("text") or "")
            if in_find or in_url_bar:
                continue
            if _is_url_like_text(txt):
                last_type_was_url = True
                continue
            last_type_was_url = False
            has_type = True
            clicked_after_type = False
        elif act in ("click", "double_click"):
            in_find = in_url_bar = False
            if has_type:
                clicked_after_type = True
        elif act == "triple_click":
            in_find = in_url_bar = False
    return bool(has_type and clicked_after_type)


def is_gui_click_mutation_candidate(seq: list[dict[str, Any]], change_kind: str) -> bool:
    """True when `seq` performs a non-navigation click outside find/URL bars and causes local_ui/structural change."""
    if change_kind not in ("local_ui", "structural"):
        return False
    in_find = False
    in_url_bar = False
    for item in seq:
        if not isinstance(item, dict):
            continue
        act = str(item.get("type") or item.get("action") or "").strip().lower()
        if act == "key":
            toks = set(_extract_key_tokens(item))
            if _is_find_shortcut(toks):
                in_find, in_url_bar = True, False
            elif _is_url_bar_shortcut(toks):
                in_url_bar, in_find = True, False
            elif "escape" in toks or "esc" in toks or "enter" in toks or "return" in toks:
                in_find = in_url_bar = False
        elif act in ("click", "double_click", "right_click"):
            if not in_find and not in_url_bar:
                return True
            in_find = in_url_bar = False
    return False


def _is_gui_mutating_seq(seq: list[dict[str, Any]]) -> bool:
    """Return True only for text input or submit/save actions, not bare clicks/navigation."""
    return bool(has_gui_text_input(seq) or is_gui_submit_like(seq))


def _gui_seq_has_reload(seq: list[dict[str, Any]]) -> bool:
    for item in seq:
        act = str(item.get("type") or item.get("action") or "").strip().lower()
        if act != "key":
            continue
        toks = set(_extract_key_tokens(item))
        if "f5" in toks or (("ctrl" in toks or "control" in toks) and "r" in toks):
            return True
    return False


def _gui_seq_has_save(seq: list[dict[str, Any]]) -> bool:
    for item in seq:
        act = str(item.get("type") or item.get("action") or "").strip().lower()
        if act != "key":
            continue
        toks = set(_extract_key_tokens(item))
        if ("ctrl" in toks or "control" in toks) and "s" in toks:
            return True
    return False


def _gui_type_needs_clear_hint(seq: list[dict[str, Any]], prev_had_clear_or_find: bool = False) -> bool:
    """True when a GUI sequence types into a field without triple_click/ctrl+a/backspace/delete or ctrl+f find."""
    has_clear = prev_had_clear_or_find
    in_find = False
    for item in seq:
        act = str(item.get("type") or item.get("action") or "").strip().lower()
        if act == "triple_click":
            has_clear = True
            in_find = False
        elif act == "key":
            toks = set(_extract_key_tokens(item))
            if ("ctrl" in toks or "control" in toks) and "f" in toks:
                in_find = True
            elif (("ctrl" in toks or "control" in toks) and "a" in toks) or "backspace" in toks or "delete" in toks:
                has_clear = True
            elif "escape" in toks or "esc" in toks or "return" in toks or "enter" in toks:
                in_find = False
        elif act == "type":
            if in_find:
                continue
            if not has_clear:
                return True
            has_clear = False
    return False


def _gui_seq_ends_with_clear_or_find(seq: list[dict[str, Any]]) -> bool:
    had_clear = False
    in_find = False
    for item in seq:
        act = str(item.get("type") or item.get("action") or "").strip().lower()
        if act == "triple_click":
            had_clear = True
            in_find = False
        elif act == "key":
            toks = set(_extract_key_tokens(item))
            if ("ctrl" in toks or "control" in toks) and "f" in toks:
                in_find = True
            elif (("ctrl" in toks or "control" in toks) and "a" in toks) or "backspace" in toks or "delete" in toks:
                had_clear = True
            elif "escape" in toks or "esc" in toks or "return" in toks or "enter" in toks:
                in_find = False
        elif act == "type":
            had_clear = False
    return had_clear or in_find


def _gui_seq_is_submit_like(seq: list[dict[str, Any]], *, prev_had_type: bool = False) -> bool:
    """Backward-compatible alias delegating to `is_gui_submit_like`."""
    return is_gui_submit_like(seq, prev_had_type=prev_had_type)


def _strip_redundant_screenshots(seq: list[dict[str, Any]], take_shot: bool) -> list[dict[str, Any]]:
    """Drop redundant screenshot actions when take_screenshot=True, keeping one if seq is all screenshots."""
    if not take_shot or len(seq) <= 1:
        return list(seq)
    non_shots = [a for a in seq if str(a.get("type") or a.get("action") or "").strip().lower() != "screenshot"]
    if non_shots:
        return non_shots
    return [seq[-1]]


def _count_effective_gui_actions(seq: list[dict[str, Any]]) -> int:
    """Count real UI actions excluding passive wait/screenshot steps."""
    return sum(
        1
        for a in seq
        if isinstance(a, dict)
        and str(a.get("type") or a.get("action") or "screenshot").strip().lower() not in ("wait", "screenshot", "")
    )


def _batch_has_blind_select_submit(seq: list[dict[str, Any]]) -> bool:
    """True when a batch clicks >=2 nearby points in the same vertical column (dropdown/select + submit risk)."""
    if len(seq) < 2:
        return False
    prev_xy: tuple[int, int] | None = None
    for a in seq:
        if not isinstance(a, dict):
            prev_xy = None
            continue
        act = str(a.get("type") or a.get("action") or "").strip().lower()
        if act in ("wait", "screenshot"):
            continue
        if act == "click" and "x" in a and "y" in a:
            try:
                cur_xy = (int(a["x"]), int(a["y"]))
            except (TypeError, ValueError):
                prev_xy = None
                continue
            if prev_xy is not None:
                if abs(cur_xy[0] - prev_xy[0]) <= 45 and abs(cur_xy[1] - prev_xy[1]) <= 180:
                    return True
            prev_xy = cur_xy
        else:
            prev_xy = None
    return False


def _is_only_scroll_gui_call(args: dict[str, Any]) -> bool:
    """True when a GUI call executes only scroll (+ optional wait/screenshot) and not scroll_stitch."""
    seq = _parse_actions_arg(args.get("actions")) or [args]
    seq = _strip_redundant_screenshots(seq, bool(args.get("take_screenshot", True)))
    acts = [str(a.get("action") or a.get("type") or "screenshot").strip().lower() for a in seq]
    if "scroll_stitch" in acts:
        return False
    core = [a for a in acts if a not in ("wait", "screenshot")]
    return bool(core) and all(a == "scroll" for a in core)


def _should_soft_block_reload(
    seq: list[dict[str, Any]],
    *,
    step_idx: int,
    last_type_step: int,
    reload_warned_for_type: int,
    last_type_submitted: bool = False,
    gui_mutated_since_verify: bool = False,
    in_error_or_loop: bool = False,
) -> bool:
    """Soft-block ctrl+r/f5 once only when actively editing an unsubmitted form."""
    if not _gui_seq_has_reload(seq):
        return False
    if step_idx - last_type_step > 3 or reload_warned_for_type == last_type_step:
        return False
    if last_type_submitted or gui_mutated_since_verify or in_error_or_loop:
        return False
    return True


def _gui_action_kind(seq: list[dict[str, Any]]) -> str:
    if not seq:
        return "click"
    kinds = [str(a.get("type") or a.get("action") or "screenshot").strip().lower() for a in seq]
    if kinds == ["scroll_stitch"]:
        return "scroll_stitch"
    if kinds and all(k == "scroll" for k in kinds):
        return "scroll"
    if kinds and all(k == "screenshot" for k in kinds):
        return "screenshot"
    last = kinds[-1]
    if last in ("scroll", "key", "double_click", "triple_click", "drag", "type"):
        return last
    return "click"


def _extract_last_click_xy(args: dict[str, Any]) -> tuple[int, int] | None:
    raw_actions = args.get("actions")
    seq = [a for a in raw_actions if isinstance(a, dict)] if isinstance(raw_actions, list) and raw_actions else [args]
    last_xy: tuple[int, int] | None = None
    for item in seq:
        act = str(item.get("action") or item.get("type") or "")
        if act in ("click", "double_click", "drag") and item.get("x") is not None and item.get("y") is not None:
            last_xy = (_coord_int(item.get("x"), 0), _coord_int(item.get("y"), 0))
    return last_xy


def _count_gui_row_band_hits(
    cur_xy: tuple[int, int] | None,
    recent_gui_states: list[tuple[Any, ...]],
    *,
    window: int = 6,
    y_tol: int = 10,
    x_tol: int = 260,
    max_low_diff_pct: float = 1.0,
) -> int:
    """Detect unproductive horizontal click sliding along the same row (low diff / noop).

    Never counts clicks that visibly changed the screen (`diff_pct >= max_low_diff_pct` and not noop),
    so legitimate horizontal tab or toolbar navigation is never blocked.
    """
    if cur_xy is None:
        return 0
    hits = 0
    xs: set[int] = {cur_xy[0]}
    for entry in recent_gui_states[-window:]:
        st_xy = entry[2] if len(entry) >= 3 else None
        st_diff = entry[3] if len(entry) >= 4 else None
        st_noop = bool(entry[4]) if len(entry) >= 5 else False
        if (
            st_xy is not None
            and abs(cur_xy[1] - st_xy[1]) <= y_tol
            and abs(cur_xy[0] - st_xy[0]) <= x_tol
        ):
            if st_diff is not None and st_diff >= max_low_diff_pct and not st_noop:
                continue
            hits += 1
            xs.add(st_xy[0])
    return hits if len(xs) >= 2 else 0


def _update_single_gui_streak(
    streak: int,
    n_eff: int,
    step_idx: int,
    *,
    is_action: bool,
    finalize_mode: bool,
) -> tuple[int, str]:
    """Advance/reset single-action GUI streak (even on low-diff/noop clicks) and emit batch nudge."""
    if not is_action or finalize_mode:
        return streak, ""
    if n_eff <= 1:
        streak += 1
    else:
        return 0, ""
    if streak >= 2 and step_idx > 4:
        nudge = (
            f"[CHIẾN LƯỢC CHUỖI]: Đã {streak} lượt liên tiếp chỉ có `1` thao tác GUI thật/lượt "
            "(`wait`/`screenshot` cuối không tính vì harness tự chụp). Chuẩn bị sẵn chuỗi `actions=[...]` (>=2 thao tác thật) theo `key='plan'` để đi ít bước hơn."
        )
        return 0, nudge
    return streak, ""


def _resolve_gui_trace_dir(logs_dir: pathlib.Path | None) -> pathlib.Path | None:
    save_flag = os.environ.get("VNPT_SAVE_GUI_TRACE", "").strip()
    env_dir = os.environ.get("VNPT_GUI_TRACE_DIR", "").strip()
    if save_flag != "1" and not env_dir:
        return None
    if logs_dir is not None:
        task_label = logs_dir.parent.name if logs_dir.name == "agent" and logs_dir.parent.name else logs_dir.name
    else:
        task_label = "unknown_task"
    safe_task_id = re.sub(r"[^A-Za-z0-9._-]+", "_", task_label).strip("_") or "task"
    if env_dir:
        return pathlib.Path(env_dir) / safe_task_id
    if logs_dir is not None:
        return logs_dir / "gui_trace"
    return pathlib.Path("kit/jobs/_gui_trace") / safe_task_id


def _save_gui_trace(
    trace_dir: pathlib.Path | None,
    *,
    step: int,
    surface: str,
    actions: Any,
    change_kind: str,
    reason: str,
    overlay_ms: float | None,
    struct_info: dict[str, str] | None,
    metrics: dict[str, Any] | None,
    raw_sha: str,
    note: str,
    raw_png_bytes: bytes | None = None,
    grid_png_bytes: bytes | None = None,
    stitch_png_bytes: bytes | None = None,
) -> None:
    if trace_dir is None:
        return
    try:
        trace_dir.mkdir(parents=True, exist_ok=True)
        if raw_png_bytes:
            (trace_dir / f"s{step:02d}_raw.png").write_bytes(raw_png_bytes)
        if grid_png_bytes:
            (trace_dir / f"s{step:02d}_grid.png").write_bytes(grid_png_bytes)
        if stitch_png_bytes:
            (trace_dir / f"s{step:02d}_stitch.png").write_bytes(stitch_png_bytes)
        rec = {
            "step": step,
            "surface": surface,
            "actions": actions,
            "change_kind": change_kind,
            "reason": reason,
            "overlay_ms": round(overlay_ms, 2) if overlay_ms is not None else None,
            "struct_info": struct_info or None,
            "metrics": metrics or None,
            "raw_sha": raw_sha,
            "note": note,
        }
        with (trace_dir / "trace.jsonl").open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception:
        pass


_MODIFIER_KEYS: frozenset[str] = frozenset({
    "ctrl", "control", "control_l", "control_r",
    "shift", "shift_l", "shift_r",
    "alt", "alt_l", "alt_r",
    "super", "super_l", "super_r", "meta", "win", "cmd",
})


def parse_blocked_gui_keys(tool_text: str) -> tuple[set[str], set[frozenset[str]]]:
    """Parse sidecar 400 blocked-key errors into (blocked_singles, blocked_combos).

    Keeps combo rejections like `['ctrl', 'plus']` or `['ctrl+plus']` strictly in
    `blocked_combos` so modifiers (`ctrl`, `shift`, `alt`, `super`) are never put
    into `blocked_singles` and legitimate combos like `ctrl+s` / `ctrl+f` remain allowed.
    """
    singles: set[str] = set()
    combos: set[frozenset[str]] = set()
    m_blk = re.search(r"bị khóa[^:\n]*:\s*\[([^\]]+)\]", tool_text or "", re.IGNORECASE)
    if not m_blk:
        return singles, combos
    raw_items = [t.strip().lower() for t in re.findall(r"['\"]([^'\"]+)['\"]", m_blk.group(1)) if t.strip()]
    if not raw_items:
        return singles, combos
    if any("+" in item and len(item) > 1 for item in raw_items):
        for item in raw_items:
            norm = [str(nk).lower() for nk in _normalize_keys_arg(item) if str(nk).strip()]
            if len(norm) >= 2:
                combos.add(frozenset(norm))
            elif len(norm) == 1 and norm[0] not in _MODIFIER_KEYS:
                singles.add(norm[0])
                if item not in _MODIFIER_KEYS:
                    singles.add(item)
        return singles, combos
    norm_all = [str(nk).lower() for rk in raw_items for nk in (_normalize_keys_arg(rk) or [rk]) if str(nk).strip()]
    if len(norm_all) >= 2 and any(t in _MODIFIER_KEYS for t in norm_all):
        combos.add(frozenset(norm_all))
    else:
        for rk in raw_items:
            if rk not in _MODIFIER_KEYS:
                singles.add(rk)
            for nk in _normalize_keys_arg(rk):
                nl = str(nk).lower()
                if nl and nl not in _MODIFIER_KEYS:
                    singles.add(nl)
    return singles, combos


def find_blocked_gui_key_hits(
    seq: list[dict[str, Any]],
    blocked_singles: set[str],
    blocked_combos: set[frozenset[str]],
) -> list[str]:
    """Return blocked key/combo labels matched by any `key` action in `seq`."""
    if not blocked_singles and not blocked_combos:
        return []
    hits: list[str] = []
    for it in seq:
        if not isinstance(it, dict):
            continue
        if str(it.get("type") or it.get("action") or "").lower() != "key":
            continue
        toks = [str(k).lower() for k in _extract_key_tokens(it)]
        if not toks:
            continue
        tok_set = frozenset(toks)
        for t in toks:
            if t in blocked_singles and t not in hits:
                hits.append(t)
        for combo in blocked_combos:
            if combo and combo.issubset(tok_set):
                label = "+".join(sorted(combo))
                if label not in hits:
                    hits.append(label)
    return hits
