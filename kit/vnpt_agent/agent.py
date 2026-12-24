"""VNPT AI Hackathon 2026 Track 2 unified harness (BaseAgent + AsyncOpenAI).

Main agent orchestration loop; cohesive helpers live under `vnpt_agent/helper/`:
- `config.py`: shared constants and regex patterns
- `compaction.py`: context compaction, windowing, and image/MIME helpers
- `probe.py`: environment probe command, schema preview, and small parsers
- `guards.py`: safety guards, error/timeout hints, routing, transcript formatting
- `workspace.py`: `WorkspaceIndex` compact state tracker
- `container_kit.py`: `/tmp/vnpt_kit.py` embedded stdlib toolkit
- `inspectors.py`: resource probe, job notifications, file-inspect builders
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import pathlib
import random
import re
import shlex
import tempfile
import time
import uuid
from typing import Any

from harbor.agents.base import AgentCapabilities, BaseAgent
from harbor.agents.terminus_2.terminus_2 import Terminus2
from harbor.environments.base import BaseEnvironment
from harbor.models.agent.context import AgentContext
from openai import (
    APIConnectionError,
    APIError,
    APIStatusError,
    AsyncOpenAI,
    BadRequestError,
    InternalServerError,
    RateLimitError,
)

from .helper import (
    BINARY_IMAGE_EXTS,
    BINARY_SHEET_EXTS,
    CHECKPOINT_STEPS,
    ENV_PROBE_CMD,
    FINALIZE_RESERVE_SEC,
    GUI_AMBER_BUDGET_SEC,
    GUI_FINALIZE_RESERVE_SEC,
    GUI_MAX_WAIT_SEC,
    GUI_PREFER_PRO,
    GUI_RED_BUDGET_SEC,
    FINALIZE_STEP_AT,
    HTTP_READ_RE,
    JOB_DIR,
    MAX_HISTORY_CHARS,
    MAX_SAVED_OUTPUT_CHARS,
    MAX_STEPS,
    MAX_TOOL_OUT_CHARS,
    MUTATION_KEYWORDS,
    NOISE_CMD_PREFIXES,
    PDF_EXTRACT_KEYWORDS,
    PIN_FACT_MAX_CHARS,
    POLICY_KEYWORDS,
    PROTECTED_DIRS,
    RATE_LIMIT_BACKOFF_SEC,
    SCHEMA_CMD_KEYWORDS,
    STEP_WARN_AT,
    TASK_SOFT_BUDGET_SEC,
    TRANSCRIPT_PATH,
    VNPT_KIT_PY,
    WorkspaceIndex,
    _attach_index_block,
    _build_windowed_messages,
    _cap_timeout,
    _check_bash_guards,
    _check_python_guards,
    _check_py_syntax,
    _checkpoint_prompt,
    _compact_messages,
    _copy_message_shallow,
    _detect_image_mime,
    _error_hint,
    _estimate_chars,
    _extract_expected_outputs,
    _extract_pdf_paths,
    _extract_probe_files,
    _extract_probe_hosts,
    _extract_probe_schema,
    _extract_probe_surfaces,
    _format_env_probe,
    _format_transcript_entry,
    _head_tail,
    _is_protected_path,
    _is_soft_api_error,
    _is_soft_html_or_api_error,
    _is_truncated_v4,
    _mutation_fingerprint_v4,
    _pick_models,
    _result_gist,
    _safe_int,
    _select_route_v3,
    _strip_last_image,
    _timeout_hint,
    _truncate,
    build_docx_inspect_py,
    build_excel_inspect_py,
    build_grid_overlay_py,
    build_text_query_py,
    build_text_read_py,
    build_verifier_messages,
    can_spawn_job,
    HISTORY_MAX,
    check_batch_surprise,
    classify_screen_change,
    compute_frame_diff_pct,
    compute_screen_metrics,
    crop_png_region,
    detect_surface_type,
    extract_probe_dossier,
    extract_probe_images,
    format_job_notifications,
    format_mutation_receipts,
    match_runtime_skill_hint,
    needs_visual_detail,
    overlay_data_url_grid,
    parse_resource_probe,
    parse_verifier_verdict,
    render_skill_block,
    select_skills,
    should_run_red_team,
    stitch_scroll_frames,
)
from .tools import SYSTEM_PROMPT, TOOL_SCHEMAS, build_system_prompt
from .trajectory import TrajectoryWriter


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


_NAV_KEYS = {
    "pagedown", "page_down", "pgdn", "next",
    "pageup", "page_up", "pgup", "prior",
    "home", "end", "down", "up",
}


def _is_gui_nav_action(item: dict[str, Any]) -> bool:
    act = str(item.get("type") or item.get("action") or "").strip().lower()
    if act in ("scroll", "screenshot"):
        return True
    if act != "key":
        return False
    raw_keys = item.get("keys")
    if isinstance(raw_keys, list) and raw_keys:
        tokens = [str(k).strip().lower() for k in raw_keys if str(k).strip()]
    else:
        k_str = str(item.get("key") or raw_keys or "").strip().lower()
        tokens = [p.strip() for p in k_str.split("+") if p.strip()] if k_str else []
    return bool(tokens) and any(t in _NAV_KEYS for t in tokens)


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


def _is_gui_mutating_seq(seq: list[dict[str, Any]]) -> bool:
    for item in seq:
        act = str(item.get("type") or item.get("action") or "screenshot").strip().lower()
        if act in ("screenshot", "wait", "scroll", "move"):
            continue
        if act == "key":
            toks = set(_extract_key_tokens(item))
            if not toks:
                continue
            if toks <= {"ctrl", "control", "f", "tab", "shift", "esc", "escape", "up", "down", "left", "right", "page_up", "page_down", "pageup", "pagedown", "home", "end", "f5", "r"}:
                continue
        if act in ("click", "double_click", "triple_click", "type", "key", "drag"):
            return True
    return False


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
    """True when a GUI sequence looks like a real Save/Approve/Reject submission."""
    has_type = prev_had_type
    has_click = False
    for item in seq:
        act = str(item.get("type") or item.get("action") or "").strip().lower()
        if act == "type":
            has_type = True
        elif act in ("click", "double_click"):
            has_click = True
        elif act == "key":
            toks = set(_extract_key_tokens(item))
            if ("enter" in toks or "return" in toks) and has_type:
                return True
            if ("ctrl" in toks or "control" in toks) and "s" in toks:
                return True
    return bool(has_type and has_click)


def _strip_redundant_screenshots(seq: list[dict[str, Any]], take_shot: bool) -> list[dict[str, Any]]:
    """Drop redundant screenshot actions when take_screenshot=True, keeping one if seq is all screenshots."""
    if not take_shot or len(seq) <= 1:
        return list(seq)
    non_shots = [a for a in seq if str(a.get("type") or a.get("action") or "").strip().lower() != "screenshot"]
    if non_shots:
        return non_shots
    return [seq[-1]]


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
    """Soft-block ctrl+r/f5 once only when actively editing an unsubmitted form (not after save/submit or on error pages)."""
    if not _gui_seq_has_reload(seq):
        return False
    if step_idx - last_type_step > 3 or reload_warned_for_type == last_type_step:
        return False
    if last_type_submitted or gui_mutated_since_verify or in_error_or_loop:
        return False
    return True


def _extract_last_mutation_step(ws_index: Any, gui_last_mutation_step: int = 0) -> int:
    """Return latest successful mutation step across workspace DB/API mutations and GUI submits."""
    best = int(gui_last_mutation_step or 0)
    muts = getattr(ws_index, "mutations", None) or []
    for entry in reversed(muts):
        m = re.match(r"bước\s+(\d+):", str(entry).strip())
        if m:
            step_val = int(m.group(1))
            if step_val > best:
                best = step_val
            break
    return best


def _is_answer_json_write_call(fn_name: str, args: dict[str, Any]) -> bool:
    if fn_name in ("write_file", "edit_file"):
        p = str(args.get("path", "") or "").replace("\\", "/").lower()
        return p.endswith("/answer.json") or p == "answer.json"
    if fn_name == "run_bash":
        cmd = str(args.get("command", "") or "").lower()
        if "answer.json" not in cmd:
            return False
        return any(tok in cmd for tok in (">", "write_text", "json.dump", ".write(", "tee ", "cp ", "mv ", "write_json"))
    if fn_name == "exec_python":
        code = str(args.get("code") or args.get("script") or "").lower()
        if "answer.json" not in code:
            return False
        if any(
            tok in code
            for tok in ("write_text", "write_bytes", "json.dump", ".write(", "write_json", "shutil.copy", "os.replace")
        ):
            return True
        return bool(
            ("open(" in code or "path(" in code)
            and re.search(r"['\"](?:[wa][bt+]*|r\+)['\"]|mode\s*=\s*['\"][wa]", code)
        )
    return False


def _should_soft_block_answer_json(
    *,
    is_gui_task: bool,
    gui_mutated_since_verify: bool,
    gui_verify_blocked_once: bool,
    elapsed: float,
    gui_submit_like_count: int,
    fn_name: str,
    args: dict[str, Any],
) -> str | None:
    """Return a one-shot soft-block warning when writing answer.json before verifying real GUI DB state."""
    if not is_gui_task or gui_verify_blocked_once or not _is_answer_json_write_call(fn_name, args):
        return None
    if gui_mutated_since_verify:
        return (
            f"CHẶN MỀM ĐỐI CHIẾU TRƯỚC KHI GHI `answer.json` ({fn_name}): Bạn vừa thao tác sửa dữ liệu trên GUI nhưng chưa tải lại/đối chiếu màn hình danh sách thật. "
            "Hãy quay lại hoặc tải lại trang danh sách trên ứng dụng, chụp màn hình kiểm tra TỪNG mã bản ghi (phòng ban, trạng thái Đã duyệt/Từ chối, reason_code, số tiền) "
            "— CHỈ ghi các mục ĐÃ thực sự bấm Lưu/Duyệt/Từ chối trên app, KHÔNG suy diễn mục chưa xử lý từ kế hoạch/memory vào `answer.json`."
        )
    if elapsed >= GUI_RED_BUDGET_SEC and gui_submit_like_count == 0:
        return (
            f"CHẶN MỀM VÙNG ĐỎ TRƯỚC KHI GHI `answer.json` ({fn_name}): Đã vào vùng ĐỎ ({int(elapsed)}s) nhưng chưa ghi nhận thao tác Lưu/Duyệt/Từ chối thật trên app. "
            "CHỈ ghi các mục ĐÃ thực sự bấm Lưu/Duyệt/Từ chối trên app, TUYỆT ĐỐI KHÔNG suy diễn mục chưa xử lý từ kế hoạch/memory vào `answer.json`."
        )
    return None


def _resolve_answer_json_verify_gate(
    *,
    is_gui_task: bool,
    gui_mutated_since_verify: bool,
    gui_verify_epoch: int,
    gui_verify_blocked_epoch: int,
    elapsed: float,
    gui_submit_like_count: int,
    fn_name: str,
    args: dict[str, Any],
) -> tuple[str | None, int, str]:
    """Unified per-mutation-epoch verify gate shared across all 4 write tools.

    Returns: (block_msg_or_None, new_blocked_epoch, passthrough_note)
    """
    if not is_gui_task or not _is_answer_json_write_call(fn_name, args):
        return None, gui_verify_blocked_epoch, ""
    already_blocked = gui_verify_blocked_epoch == gui_verify_epoch
    blk = _should_soft_block_answer_json(
        is_gui_task=is_gui_task,
        gui_mutated_since_verify=gui_mutated_since_verify,
        gui_verify_blocked_once=already_blocked,
        elapsed=elapsed,
        gui_submit_like_count=gui_submit_like_count,
        fn_name=fn_name,
        args=args,
    )
    if blk:
        return blk, gui_verify_epoch, ""
    if already_blocked and (
        gui_mutated_since_verify
        or (elapsed >= GUI_RED_BUDGET_SEC and gui_submit_like_count == 0)
    ):
        return (
            None,
            gui_verify_blocked_epoch,
            "\n(Lưu ý: đã cho qua ghi `answer.json` sau lần chặn mềm trước trong cùng lượt chưa đối chiếu — hãy tải lại/kiểm tra màn hình thật trước khi `finish`.)",
        )
    return None, gui_verify_blocked_epoch, ""


_SOFT_OUTPUT_ISSUE_RE = re.compile(r"JSON rỗng hoặc mọi danh sách đều rỗng|có \d+ dòng trống ở cuối CSV")


def _classify_output_issues(out_check: str) -> tuple[list[str], list[str]]:
    """Split `_validate_outputs` ISSUES into (hard_issues, soft_issues)."""
    if "ISSUES:" not in (out_check or ""):
        return [], []
    tail = out_check.split("ISSUES:", 1)[1].strip()
    if not tail:
        return [], []
    hard: list[str] = []
    soft: list[str] = []
    for raw in tail.split(" | "):
        item = raw.strip()
        if not item:
            continue
        if _SOFT_OUTPUT_ISSUE_RE.search(item):
            soft.append(item)
        else:
            hard.append(item)
    return hard, soft


def _warn_suspicious_money_scale(payload_text: str, context_text: str) -> str:
    """Warn if an answer.json money total looks truncated by 1000x (e.g. 26910 vs millions context)."""
    if not payload_text or not context_text:
        return ""
    ctx = context_text.lower()
    has_million_ctx = bool(
        re.search(r"triệu|\b\d{1,3}(?:[.,]\d{3}){2,}\b|\b\d{7,}\b", ctx)
    )
    if not has_million_ctx:
        return ""
    try:
        obj = json.loads(payload_text)
    except Exception:
        return ""
    suspects: list[str] = []

    def _walk(node: Any, prefix: str = "") -> None:
        if isinstance(node, dict):
            for k, v in node.items():
                kl = str(k).lower()
                if isinstance(v, (int, float)) and not isinstance(v, bool):
                    if any(tk in kl for tk in ("tong_tien", "tong_da_duyet", "tong_duyet", "total_amount", "so_tien_duyet")):
                        if 0 < v < 100_000:
                            suspects.append(f"{prefix}{k}={v}")
                else:
                    _walk(v, f"{prefix}{k}.")
        elif isinstance(node, list):
            for idx, item in enumerate(node[:20]):
                _walk(item, f"{prefix}[{idx}].")

    _walk(obj)
    if not suspects:
        return ""
    return (
        f"\nCẢNH BÁO ĐƠN VỊ TIỀN: Phát hiện {', '.join(suspects[:3])} có giá trị < 100,000 trong khi ngữ cảnh có số tiền triệu — "
        "kiểm tra lại xem có bị thiếu `000` (đơn vị đồng) không!"
    )


def _compute_llm_cap(active_model: str, elapsed: float, soft_budget: float = TASK_SOFT_BUDGET_SEC) -> float:
    """Compute dynamic per-call LLM timeout so a late API spike never blows past 540s."""
    base = 45.0 if "pro" in (active_model or "").lower() else 35.0
    rem = max(12.0, soft_budget - elapsed)
    if elapsed >= 400.0:
        return min(base, max(12.0, (soft_budget - 10.0) - elapsed))
    return min(base, rem)


def _format_budget_line(
    step_idx: int,
    elapsed: float,
    *,
    is_gui: bool = True,
    target_steps: int = 28,
    soft_budget: float = TASK_SOFT_BUDGET_SEC,
) -> str:
    """Compact 3-zone pacing indicator for all 4 task surfaces placed at the end of dynamic context."""
    rem = max(0, int(soft_budget - elapsed))
    if is_gui:
        if elapsed >= GUI_RED_BUDGET_SEC:
            zone = "ĐỎ: dừng mở mục mới — lưu form đang mở, CHỈ ghi mục ĐÃ thực sự bấm Lưu/Duyệt/Từ chối trên DB thật vào answer.json (TUYỆT ĐỐI KHÔNG suy diễn mục chưa bấm từ kế hoạch), rồi gọi finish ngay!"
        elif elapsed >= GUI_AMBER_BUDGET_SEC:
            zone = "VÀNG: chốt nhanh mục còn lại theo batch, bỏ đọc lại PDF/view_image phụ."
        else:
            zone = "XANH: ưu tiên gộp actions=[...] & gọi song song pin_fact/answer.json."
    else:
        if elapsed >= GUI_RED_BUDGET_SEC:
            zone = "ĐỎ: ghi ngay kết quả ĐÃ xác minh thật (không bịa mục chưa kiểm chứng) vào /app/output/ rồi gọi finish ngay!"
        elif elapsed >= GUI_AMBER_BUDGET_SEC:
            zone = "VÀNG: ngừng đọc/dò thêm nguồn phụ, ưu tiên xuất /app/output/answer.json (hoặc file đích) đúng định dạng và kiểm chứng nhanh."
        else:
            zone = "XANH: lập kế hoạch, gộp lệnh vào exec_python/run_parallel, ghi dần kết quả thật."
    return f"[NHỊP: S{step_idx}/{target_steps} | {int(elapsed)}s/{int(soft_budget)}s | còn {rem}s] {zone}"


def _format_gui_budget_line(step_idx: int, elapsed: float, *, target_steps: int = 28, soft_budget: float = TASK_SOFT_BUDGET_SEC) -> str:
    """Backward-compatible GUI alias for `_format_budget_line`."""
    return _format_budget_line(step_idx, elapsed, is_gui=True, target_steps=target_steps, soft_budget=soft_budget)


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
    recent_gui_states: list[tuple[str, str, tuple[int, int] | None]],
    *,
    window: int = 6,
    y_tol: int = 10,
    x_tol: int = 260,
) -> int:
    """Detect horizontal click sliding along the same table row (evading ±15px 2D guard)."""
    if cur_xy is None:
        return 0
    hits = 0
    xs: set[int] = {cur_xy[0]}
    for _, _, st_xy in recent_gui_states[-window:]:
        if (
            st_xy is not None
            and abs(cur_xy[1] - st_xy[1]) <= y_tol
            and abs(cur_xy[0] - st_xy[0]) <= x_tol
        ):
            hits += 1
            xs.add(st_xy[0])
    return hits if len(xs) >= 2 else 0


_X11_KEY_ALIASES: dict[str, str] = {
    "enter": "Return",
    "return": "Return",
    "kp_enter": "Return",
    "esc": "Escape",
    "escape": "Escape",
    "tab": "Tab",
    "space": "space",
    "backspace": "BackSpace",
    "delete": "Delete",
    "del": "Delete",
    "pagedown": "Page_Down",
    "page_down": "Page_Down",
    "pgdn": "Page_Down",
    "pageup": "Page_Up",
    "page_up": "Page_Up",
    "pgup": "Page_Up",
    "home": "Home",
    "end": "End",
    "up": "Up",
    "down": "Down",
    "left": "Left",
    "right": "Right",
    "ctrl": "ctrl",
    "control": "ctrl",
    "control_l": "ctrl",
    "control_r": "ctrl",
    "alt": "alt",
    "alt_l": "alt",
    "alt_r": "alt",
    "shift": "shift",
    "shift_l": "shift",
    "shift_r": "shift",
    "super": "super",
    "meta": "super",
}


def _normalize_x11_key(item: dict[str, Any]) -> str:
    raw_keys = item.get("keys")
    src = raw_keys if (raw_keys is not None and raw_keys != [] and raw_keys != "") else (item.get("key") or "Return")
    mapped = _normalize_keys_arg(src, key_alias=_X11_KEY_ALIASES)
    return "+".join(mapped) if mapped else "Return"


class VNPTBuilderAgent(BaseAgent):
    """Primary unversioned Track 2 harness entry point (`vnpt_agent.agent:VNPTBuilderAgent`)."""

    MODEL_CONNECTION = Terminus2.MODEL_CONNECTION
    capabilities = AgentCapabilities(base_url=True)

    @staticmethod
    def name() -> str:
        return "vnpt-builder"

    def version(self) -> str:
        return "4.2.1"

    async def setup(self, environment: BaseEnvironment) -> None:
        pass

    async def _exec(self, env: BaseEnvironment, cmd: str, timeout_sec: int = 60) -> tuple[int, str, str]:
        timeout_sec = max(5, min(int(timeout_sec or 60), 180))
        try:
            res = await env.exec(cmd, cwd="/app", timeout_sec=timeout_sec)
            return res.return_code, res.stdout or "", res.stderr or ""
        except (TimeoutError, RuntimeError) as exc:
            if "timed out" in str(exc).lower() or isinstance(exc, TimeoutError):
                return 124, "", f"Command timed out after {timeout_sec}s"
            raise

    async def _upload_text(self, env: BaseEnvironment, remote_path: str, text: str) -> None:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", suffix=".tmp", delete=False) as tf:
            tf.write(text)
            local_path = pathlib.Path(tf.name)
        try:
            parent = str(pathlib.PurePosixPath(remote_path).parent)
            if parent and parent != ".":
                await env.exec(f"mkdir -p {shlex.quote(parent)}", cwd="/app", timeout_sec=15)
            await env.upload_file(local_path, remote_path)
        finally:
            local_path.unlink(missing_ok=True)

    async def _snapshot_hashes(self, env: BaseEnvironment) -> dict[str, str]:
        py = (
            "import hashlib, json, os\n"
            f"roots = {PROTECTED_DIRS!r}\n"
            "out = {}\n"
            "for r in roots:\n"
            "  if not os.path.isdir(r): continue\n"
            "  for dp, _, fns in os.walk(r):\n"
            "    for fn in sorted(fns):\n"
            "      p = os.path.join(dp, fn)\n"
            "      try:\n"
            "        h = hashlib.sha256()\n"
            "        with open(p, 'rb') as f:\n"
            "          for b in iter(lambda: f.read(65536), b''): h.update(b)\n"
            "        out[p] = h.hexdigest()\n"
            "      except OSError: pass\n"
            "print(json.dumps(out))\n"
        )
        rc, out, _ = await self._exec(env, f"python3 -c {shlex.quote(py)}", timeout_sec=30)
        if rc != 0 or not out.strip():
            return {}
        try:
            return json.loads(out.strip().splitlines()[-1])
        except ValueError:
            return {}


    async def _overlay_grid_and_read(
        self,
        env: BaseEnvironment,
        raw_path: str,
        grid_path: str,
        *,
        click_xy: tuple[int, int] | None = None,
        max_dim: int = 1280,
        thumb_out: list[bytes] | None = None,
        prev_frame: tuple[int, int, bytes] | None = None,
        frame_out: list[tuple[int, int, bytes]] | None = None,
        roi_diff_out: list[float] | None = None,
        roi_stats_out: list[tuple[float, float]] | None = None,
        overlay_ms_out: list[float] | None = None,
        raw_bytes_out: list[bytes] | None = None,
        grid_bytes_out: list[bytes] | None = None,
    ) -> tuple[str | None, str]:
        data_url, info = await self._read_image_data_url(env, raw_path, max_dim=max_dim)
        if data_url and data_url.startswith("data:image/png;base64,"):
            try:
                t_ov0 = time.monotonic()
                if raw_bytes_out is not None:
                    raw_bytes_out.append(base64.b64decode(data_url[len("data:image/png;base64,") :]))
                ov_url, w, h, thumb, ok = overlay_data_url_grid(
                    data_url,
                    click_xy=click_xy,
                    step=100,
                    prev_frame=prev_frame,
                    frame_out=frame_out,
                    roi_diff_out=roi_diff_out,
                    roi_stats_out=roi_stats_out,
                )
                ov_ms = (time.monotonic() - t_ov0) * 1000.0
                if overlay_ms_out is not None:
                    overlay_ms_out.append(ov_ms)
                if ok:
                    if grid_bytes_out is not None and ov_url.startswith("data:image/png;base64,"):
                        grid_bytes_out.append(base64.b64decode(ov_url[len("data:image/png;base64,") :]))
                    if thumb_out is not None and thumb is not None:
                        thumb_out.append(thumb)
                    mark = f", chữ thập đỏ @({int(click_xy[0])},{int(click_xy[1])})" if click_xy is not None else ""
                    return ov_url, f"Đã tải ảnh {raw_path} ({w}x{h}, lưới 100px{mark})"
            except Exception:
                pass
        # Fallback for non-PNG screenshots or unexpected host overlay errors.
        read_path = raw_path
        try:
            ov_py = build_grid_overlay_py(raw_path, grid_path, click_xy=click_xy)
            orc, oout, _ = await self._exec(env, f"python3 -c {shlex.quote(ov_py)}", timeout_sec=12)
            if orc == 0 and "GRID=OK" in (oout or ""):
                read_path = grid_path
        except Exception:
            read_path = raw_path
        if read_path == raw_path and data_url:
            return data_url, info
        return await self._read_image_data_url(env, read_path, max_dim=max_dim)

    async def _run_x11_gui(
        self,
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
            dy_st = _coord_int(seq[0].get("dy"), -8) or -8
            sx = _coord_int(seq[0].get("x"), 640)
            sy = _coord_int(seq[0].get("y"), 360)
            sc_clicks = max(1, min(abs(dy_st), 10))
            frames_b: list[bytes] = []
            prev_raw_st: bytes | None = None
            last_hash_st: list[str] = []
            last_thumb_st: list[bytes] = []
            last_frame_st: list[tuple[int, int, bytes]] = []
            for sc_i in range(max_scrolls + 1):
                if sc_i > 0:
                    await self._run_x11_gui(
                        env,
                        {"actions": [{"action": "scroll", "x": sx, "y": sy, "scroll_dir": "down" if dy_st < 0 else "up", "scroll_clicks": sc_clicks}, {"action": "wait", "seconds": 0.35}], "take_screenshot": False},
                        display=display,
                    )
                shot_raw_list: list[bytes] = []
                shot_hash_list: list[str] = []
                shot_thumb_list: list[bytes] = []
                shot_frame_list: list[tuple[int, int, bytes]] = []
                await self._run_x11_gui(
                    env,
                    {"action": "screenshot", "take_screenshot": True},
                    display=display,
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
                        from .helper.png_grid import _compute_thumb, _decode_png_rgb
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
        rc, out, err = await self._exec(env, " && ".join(cmds), timeout_sec=min(45, 25 + 3 * len(seq)))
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
            data_url, info = await self._overlay_grid_and_read(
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


    async def _edit_file(
        self,
        env: BaseEnvironment,
        path: str,
        target: str = "",
        replacement: str = "",
        *,
        edits: list[dict[str, Any]] | None = None,
    ) -> tuple[bool, str]:
        """Apply one or more exact unique search-and-replace hunks atomically inside container."""
        hunks: list[dict[str, str]] = []
        if isinstance(edits, list) and edits:
            for item in edits:
                if isinstance(item, dict) and str(item.get("target", "")):
                    hunks.append({"target": str(item.get("target", "")), "replacement": str(item.get("replacement", ""))})
        elif target:
            hunks.append({"target": target, "replacement": replacement})
        if not hunks:
            return False, "ERR:Không có đoạn sửa hợp lệ (`target` hoặc `edits`)."
        payload_path = "/tmp/.vnpt_edit_payload.json"
        payload = json.dumps({"path": path, "edits": hunks}, ensure_ascii=False)
        await self._upload_text(env, payload_path, payload)
        py = (
            "import json, os, sys\n"
            f"d = json.load(open({payload_path!r}, encoding='utf-8'))\n"
            "p, hunks = d['path'], d['edits']\n"
            "if not os.path.isfile(p):\n"
            "  print(f'ERR:Không tìm thấy tệp {p}'); sys.exit(1)\n"
            "with open(p, 'r', encoding='utf-8', errors='replace', newline='') as f:\n"
            "  orig = f.read()\n"
            "txt = orig\n"
            "crlf = orig.count('\\r\\n')\n"
            "lf_only = orig.count('\\n') - crlf\n"
            "eol = '\\r\\n' if crlf > 0 and crlf >= lf_only else '\\n'\n"
            "for idx, h in enumerate(hunks, 1):\n"
            "  tgt, rep = h['target'], h['replacement']\n"
            "  cnt = txt.count(tgt)\n"
            "  if cnt == 1:\n"
            "    rep_use = rep.replace('\\r\\n', '\\n')\n"
            "    if eol == '\\r\\n': rep_use = rep_use.replace('\\n', '\\r\\n')\n"
            "    txt = txt.replace(tgt, rep_use, 1)\n"
            "    continue\n"
            "  if cnt == 0:\n"
            "    ntxt = txt.replace('\\r\\n', '\\n')\n"
            "    ntgt = tgt.replace('\\r\\n', '\\n')\n"
            "    ncnt = ntxt.count(ntgt)\n"
            "    if ncnt == 1:\n"
            "      nrep = rep.replace('\\r\\n', '\\n')\n"
            "      txt = ntxt.replace(ntgt, nrep, 1)\n"
            "      if eol == '\\r\\n': txt = txt.replace('\\n', '\\r\\n')\n"
            "      continue\n"
            "    cnt = ncnt\n"
            "  if cnt == 0:\n"
            "    print(f'ERR:Hunk #{idx} không tìm thấy đoạn target chính xác (kiểm tra thụt lề/xuống dòng).'); sys.exit(1)\n"
            "  print(f'ERR:Hunk #{idx} xuất hiện {cnt} lần, hãy gửi kèm thêm dòng xung quanh để khớp đúng 1 lần.'); sys.exit(1)\n"
            "tmp = p + '.vnpt_tmp'\n"
            "try:\n"
            "  with open(tmp, 'w', encoding='utf-8', newline='') as f:\n"
            "    f.write(txt)\n"
            "  os.replace(tmp, p)\n"
            "except Exception:\n"
            "  try:\n"
            "    os.remove(tmp)\n"
            "  except OSError:\n"
            "    pass\n"
            "  raise\n"
            "print(f'OK:{p} ({len(hunks)} hunk, {len(orig)} -> {len(txt)} chars)')\n"
        )
        rc, out, err = await self._exec(env, f"python3 -c {shlex.quote(py)}", timeout_sec=20)
        if rc != 0:
            return False, (out + err).strip()[:600]
        return True, out.strip()

    @staticmethod
    def _gui_desktop_payload(item: dict[str, Any]) -> tuple[str, dict[str, Any]]:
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

    @classmethod
    def _gui_desktop_payloads(cls, item: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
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
        return [cls._gui_desktop_payload(item)]

    @staticmethod
    def _normalize_gui_args(args: dict[str, Any]) -> dict[str, Any]:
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

    async def _run_gui_desktop(
        self,
        env: BaseEnvironment,
        args: dict[str, Any],
        *,
        click_xy: tuple[int, int] | None = None,
        raw_hash_out: list[str] | None = None,
        thumb_out: list[bytes] | None = None,
        prev_frame: tuple[int, int, bytes] | None = None,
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
            dy_st = _coord_int(seq[0].get("dy"), -8) or -8
            dy_st = max(-10, min(10, dy_st))
            sx = _coord_int(seq[0].get("x"), 640)
            sy = _coord_int(seq[0].get("y"), 360)
            frames_b: list[bytes] = []
            prev_raw_st: bytes | None = None
            last_hash_st: list[str] = []
            last_thumb_st: list[bytes] = []
            last_frame_st: list[tuple[int, int, bytes]] = []
            for sc_i in range(max_scrolls + 1):
                if sc_i > 0:
                    await self._run_gui_desktop(
                        env,
                        {"actions": [{"type": "scroll", "x": sx, "y": sy, "dy": dy_st}, {"type": "wait", "seconds": 0.35}], "take_screenshot": False},
                    )
                shot_raw_list: list[bytes] = []
                shot_hash_list: list[str] = []
                shot_thumb_list: list[bytes] = []
                shot_frame_list: list[tuple[int, int, bytes]] = []
                await self._run_gui_desktop(
                    env,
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
                        from .helper.png_grid import _compute_thumb, _decode_png_rgb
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

        take_shot = bool(args.get("take_screenshot", True))
        seq = _strip_redundant_screenshots(seq, take_shot)
        payloads: list[tuple[str, dict[str, Any]]] = []
        for item in seq:
            payloads.extend(self._gui_desktop_payloads(item))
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

        py = (
            "import hashlib, json, os, time, urllib.error, urllib.request\n"
            "if not os.path.exists('/app/.gui_token'):\n"
            "  print('NO_GUI_TOKEN: Môi trường này không có dịch vụ gui.local:8000 (/app/.gui_token không tồn tại). Hãy dùng run_bash/HTTP API hoặc x11_gui nếu có DISPLAY=:99.')\n"
            "  raise SystemExit(2)\n"
            "tok = open('/app/.gui_token').read().strip()\n"
            "hdr = {'Authorization': 'Bearer ' + tok, 'Content-Type': 'application/json'}\n"
            f"items = {json.dumps(non_shot_payloads)!r}\n"
            "for i, pl in enumerate(json.loads(items)):\n"
            "  req = urllib.request.Request('http://gui.local:8000/v1/action', data=json.dumps(pl).encode(), headers=hdr, method='POST')\n"
            "  try:\n"
            "    with urllib.request.urlopen(req, timeout=20) as r:\n"
            "      print(f'ACT[{i}]:', r.read().decode('utf-8', 'replace')[:300])\n"
            "  except urllib.error.HTTPError as he:\n"
            "    print(f'ACT_HTTP_ERR[{i}]:', he.code, he.read().decode('utf-8', 'replace')[:400])\n"
            "    raise SystemExit(1)\n"
            "  time.sleep(0.08)\n"
            f"if {need_shot!r}:\n"
            "  req2 = urllib.request.Request('http://gui.local:8000/v1/screenshot', headers={'Authorization': 'Bearer ' + tok})\n"
            "  with urllib.request.urlopen(req2, timeout=20) as r2:\n"
            "    raw_bytes = r2.read()\n"
            "    open('/tmp/gui_shot.png', 'wb').write(raw_bytes)\n"
            "    print('RAW_SHA=' + hashlib.sha256(raw_bytes).hexdigest())\n"
            "  print('SHOT_OK')\n"
        )
        if chk_indices:
            prev_chk_png = None
            total_pl = len(non_shot_payloads)
            start_i = 0
            while start_i < total_pl:
                end_i = start_i
                while end_i < total_pl - 1 and end_i not in chk_indices:
                    end_i += 1
                sub_items = non_shot_payloads[start_i : end_i + 1]
                sub_need_shot = (end_i == total_pl - 1 and need_shot) or (end_i in chk_indices)
                sub_py = (
                    "import hashlib, json, os, time, urllib.error, urllib.request\n"
                    "if not os.path.exists('/app/.gui_token'):\n"
                    "  print('NO_GUI_TOKEN'); raise SystemExit(2)\n"
                    "tok = open('/app/.gui_token').read().strip()\n"
                    "hdr = {'Authorization': 'Bearer ' + tok, 'Content-Type': 'application/json'}\n"
                    f"items = {json.dumps(sub_items)!r}\n"
                    "for i, pl in enumerate(json.loads(items)):\n"
                    "  req = urllib.request.Request('http://gui.local:8000/v1/action', data=json.dumps(pl).encode(), headers=hdr, method='POST')\n"
                    "  with urllib.request.urlopen(req, timeout=20) as r:\n"
                    "    r.read()\n"
                    "  time.sleep(0.08)\n"
                    f"if {sub_need_shot!r}:\n"
                    "  req2 = urllib.request.Request('http://gui.local:8000/v1/screenshot', headers={'Authorization': 'Bearer ' + tok})\n"
                    "  with urllib.request.urlopen(req2, timeout=20) as r2:\n"
                    "    rb = r2.read()\n"
                    "    open('/tmp/gui_shot.png', 'wb').write(rb)\n"
                    "    print('RAW_SHA=' + hashlib.sha256(rb).hexdigest())\n"
                    "  print('SHOT_OK')\n"
                )
                rc_s, out_s, err_s = await self._exec(env, f"python3 -c {shlex.quote(sub_py)}", timeout_sec=min(45, 20 + 3 * len(sub_items)))
                if rc_s != 0:
                    return f"gui_desktop lỗi tại {start_i + 1}/{total_pl} (rc={rc_s}): {(out_s + err_s)[:1500]}", None
                if end_i in chk_indices and "SHOT_OK" in out_s:
                    cur_raw_l: list[bytes] = []
                    cur_url, cur_info = await self._overlay_grid_and_read(
                        env, "/tmp/gui_shot.png", "/tmp/gui_shot_grid.png", click_xy=click_xy, max_dim=1280,
                        thumb_out=thumb_out if end_i == total_pl - 1 else None,
                        prev_frame=prev_frame, frame_out=frame_out if end_i == total_pl - 1 else None,
                        roi_diff_out=roi_diff_out if end_i == total_pl - 1 else None,
                        roi_stats_out=roi_stats_out if end_i == total_pl - 1 else None,
                        overlay_ms_out=overlay_ms_out if end_i == total_pl - 1 else None,
                        raw_bytes_out=cur_raw_l,
                        grid_bytes_out=grid_bytes_out if end_i == total_pl - 1 else None,
                    )
                    cur_png = cur_raw_l[-1] if cur_raw_l else None
                    if prev_chk_png and cur_png:
                        trig_act = str(non_shot_payloads[end_i].get("type") or "action")
                        trig_xy = (
                            (_coord_int(non_shot_payloads[end_i].get("x"), 0), _coord_int(non_shot_payloads[end_i].get("y"), 0))
                            if non_shot_payloads[end_i].get("x") is not None and non_shot_payloads[end_i].get("y") is not None
                            else None
                        )
                        nxt_has_type = any(str(x.get("type") or "").lower() == "type" for x in non_shot_payloads[end_i + 1 :])
                        ab, ab_reason = check_batch_surprise(prev_chk_png, cur_png, trig_xy, expect_nav=not nxt_has_type)
                        if ab:
                            aborted_msg = f"DỪNG ở {end_i + 1}/{total_pl}: bất thường sau `{trig_act}` ({ab_reason}) — dừng để tránh gõ mù."
                            if raw_bytes_out is not None and cur_png:
                                raw_bytes_out.append(cur_png)
                            if raw_hash_out is not None:
                                for ln in out_s.splitlines():
                                    if ln.startswith("RAW_SHA="):
                                        raw_hash_out.append(ln.split("=", 1)[1].strip())
                            return (aborted_msg + "\n" + cur_info).strip(), cur_url
                    prev_chk_png = cur_png
                if end_i == total_pl - 1:
                    if raw_hash_out is not None:
                        for ln in out_s.splitlines():
                            if ln.startswith("RAW_SHA="):
                                raw_hash_out.append(ln.split("=", 1)[1].strip())
                    if need_shot and "SHOT_OK" in out_s:
                        data_url, shot_info = await self._overlay_grid_and_read(
                            env, "/tmp/gui_shot.png", "/tmp/gui_shot_grid.png", click_xy=click_xy, max_dim=1280,
                            thumb_out=thumb_out, prev_frame=prev_frame, frame_out=frame_out,
                            roi_diff_out=roi_diff_out, roi_stats_out=roi_stats_out,
                            overlay_ms_out=overlay_ms_out, raw_bytes_out=raw_bytes_out, grid_bytes_out=grid_bytes_out,
                        )
                        return f"EXEC {total_pl}/{total_pl} ok\n{shot_info}", data_url
                    return f"EXEC {total_pl}/{total_pl} ok", None
                start_i = end_i + 1
        rc, out, err = await self._exec(env, f"python3 -c {shlex.quote(py)}", timeout_sec=min(55, 30 + 3 * len(non_shot_payloads)))
        if rc != 0:
            return f"gui_desktop lỗi (rc={rc}): {(out + err)[:1500]}", None
        if raw_hash_out is not None:
            for ln in out.splitlines():
                if ln.startswith("RAW_SHA="):
                    raw_hash_out.append(ln.split("=", 1)[1].strip())
                    break
        data_url = None
        if need_shot and "SHOT_OK" in out:
            data_url, shot_info = await self._overlay_grid_and_read(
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

    async def _is_protected_in_container(self, env: BaseEnvironment, path: str) -> bool:
        if _is_protected_path(path):
            return True
        py = (
            "import os, sys; p = os.path.realpath(sys.argv[1]); "
            f"roots = {PROTECTED_DIRS!r}; "
            "print('1' if any(p == r or p.startswith(r + '/') for r in roots) else '0')"
        )
        rc, out, _ = await self._exec(env, f"python3 -c {shlex.quote(py)} {shlex.quote(path)}", timeout_sec=8)
        return rc == 0 and out.strip() == "1"

    async def _read_image_data_url(self, env: BaseEnvironment, path: str, max_dim: int = 1280) -> tuple[str | None, str]:
        if path.lower().endswith(".pdf"):
            return (
                None,
                f"{path} là tệp PDF, không phải ảnh. Hãy dùng `read_file` trực tiếp trên tệp PDF để tự trích text hoặc chuyển OCR.",
            )
        py = (
            "import base64, io, os, sys\n"
            f"p = {path!r}\n"
            f"md = {int(max_dim)!r}\n"
            "if not os.path.isfile(p):\n"
            "  print('ERR:file not found'); sys.exit(0)\n"
            "raw = open(p, 'rb').read()\n"
            "mime = None\n"
            "if raw.startswith(b'\\x89PNG\\r\\n\\x1a\\n'): mime = 'image/png'\n"
            "elif raw.startswith(b'\\xff\\xd8\\xff'): mime = 'image/jpeg'\n"
            "elif raw.startswith(b'RIFF') and len(raw) >= 12 and raw[8:12] == b'WEBP': mime = 'image/webp'\n"
            "elif raw.startswith((b'GIF87a', b'GIF89a')): mime = 'image/gif'\n"
            "elif raw.startswith(b'BM'): mime = 'image/bmp'\n"
            "if mime is None:\n"
            "  print('ERR:not a valid image (magic bytes mismatch)'); sys.exit(0)\n"
            "try:\n"
            "  from PIL import Image\n"
            "  im = Image.open(io.BytesIO(raw)); im.load()\n"
            "  w, h = im.size\n"
            "  if max(w, h) > md:\n"
            "    s = md / float(max(w, h))\n"
            "    im = im.resize((max(1, int(w*s)), max(1, int(h*s))), Image.LANCZOS)\n"
            "  buf = io.BytesIO(); im.save(buf, format='PNG')\n"
            "  raw = buf.getvalue(); mime = 'image/png'\n"
            "  info = f'{w}x{h}->{im.size[0]}x{im.size[1]} bytes={len(raw)}'\n"
            "except Exception as e:\n"
            "  info = f'raw {mime} bytes={len(raw)} note={e}'\n"
            "  if len(raw) > 300000:\n"
            "    import subprocess, tempfile, os\n"
            "    tmp = tempfile.mktemp(suffix='.jpg', prefix='vnpt_rsz_')\n"
            "    try:\n"
            "      r = subprocess.run(['convert', p, '-resize', f'{md}x{md}>', '-quality', '82', tmp], capture_output=True, timeout=15)\n"
            "      if r.returncode == 0 and os.path.exists(tmp) and 0 < os.path.getsize(tmp) < len(raw):\n"
            "        raw = open(tmp, 'rb').read(); mime = 'image/jpeg'\n"
            "        info = f'convert->{md}px jpeg bytes={len(raw)}'\n"
            "    except Exception:\n"
            "      pass\n"
            "    finally:\n"
            "      try:\n"
            "        if os.path.exists(tmp): os.remove(tmp)\n"
            "      except Exception: pass\n"
            "print('OK|' + mime + '|' + info)\n"
            "print(base64.b64encode(raw).decode('ascii'))\n"
        )
        rc, out, err = await self._exec(env, f"python3 -c {shlex.quote(py)}", timeout_sec=30)
        if rc != 0:
            return None, f"Lỗi đọc ảnh (rc={rc}): {err or out}"
        lines = out.strip().splitlines()
        if not lines or not lines[0].startswith("OK|"):
            return None, f"Không đọc được ảnh {path}: {out or err}"
        _, mime, info = lines[0].split("|", 2)
        b64 = "".join(lines[1:])
        return f"data:{mime};base64,{b64}", f"Đã tải ảnh {path} ({info})"

    async def _validate_outputs(self, env: BaseEnvironment, expected_outputs: list[str] | None = None) -> str:
        """Check JSON/CSV (including trailing blank rows)/XLSX (with stdlib fallback & formula error scan) in /app/output."""
        exp_json = json.dumps(expected_outputs or [], ensure_ascii=False)
        py = (
            "import csv, json, os, sys, zipfile, xml.etree.ElementTree as ET\n"
            "root = '/app/output'\n"
            "ERR_TOKS = ('#REF!', '#DIV/0!', '#VALUE!', '#NAME?', '#N/A', '#NUM!', '#SPILL!', '#CALC!', '#NULL!')\n"
            f"expected = json.loads({exp_json!r})\n"
            "if not os.path.isdir(root): print('NO_OUTPUT_DIR'); raise SystemExit(0)\n"
            "issues, files, found_set = [], [], set()\n"
            "for dp, _, fns in os.walk(root):\n"
            "  for fn in sorted(fns):\n"
            "    p = os.path.join(dp, fn)\n"
            "    found_set.add(p)\n"
            "    sz = os.path.getsize(p)\n"
            "    files.append(f'{p} ({sz}B)')\n"
            "    if p.endswith('.json'):\n"
            "      try:\n"
            "        _obj = json.load(open(p, encoding='utf-8'))\n"
            "        if _obj in ([], {}) or (isinstance(_obj, dict) and _obj and all(isinstance(v, (list, dict)) and not v for v in _obj.values())):\n"
            "          issues.append(f'{p}: JSON rỗng hoặc mọi danh sách đều rỗng (kiểm tra lại phân trang API total/page/offset và quy chế nguồn trước khi chốt)')\n"
            "      except Exception as e: issues.append(f'{p}: JSON lỗi ({e})')\n"
            "    elif p.endswith('.csv'):\n"
            "      try:\n"
            "        raw_rows = list(csv.reader(open(p, encoding='utf-8-sig', newline='')))\n"
            "        files[-1] += f' rows={len(raw_rows)}'\n"
            "        blank_tail = 0\n"
            "        for r in reversed(raw_rows):\n"
            "          if not any(c.strip() for c in r): blank_tail += 1\n"
            "          else: break\n"
            "        if blank_tail:\n"
            "          issues.append(f'{p}: có {blank_tail} dòng trống ở cuối CSV')\n"
            "      except Exception as e: issues.append(f'{p}: CSV lỗi ({e})')\n"
            "    elif p.endswith('.xlsx'):\n"
            "      try:\n"
            "        import openpyxl\n"
            "        wb_f = openpyxl.load_workbook(p, read_only=True, data_only=False)\n"
            "        wb_v = openpyxl.load_workbook(p, read_only=True, data_only=True)\n"
            "        info = ', '.join(f'{s}:{wb_f[s].max_row}r' for s in wb_f.sheetnames[:4])\n"
            "        uncached, ferrs = 0, []\n"
            "        for s in wb_f.sheetnames[:6]:\n"
            "          ws_f, ws_v = wb_f[s], wb_v[s]\n"
            "          for rf, rv in zip(ws_f.iter_rows(max_row=500, values_only=True), ws_v.iter_rows(max_row=500, values_only=True)):\n"
            "            for cf, cv in zip(rf, rv):\n"
            "              if isinstance(cf, str) and cf.startswith('=') and cv is None:\n"
            "                uncached += 1\n"
            "              elif isinstance(cv, str) and any(tok in cv for tok in ERR_TOKS):\n"
            "                if len(ferrs) < 5: ferrs.append(f'{s}:{cv}')\n"
            "        wb_f.close(); wb_v.close()\n"
            "        files[-1] += f' sheets=[{info}]'\n"
            "        if uncached:\n"
            "          issues.append(f'{p}: có {uncached} ô công thức chưa có giá trị tính sẵn (cần chạy vnpt_kit.recalc_xlsx hoặc ghi số trực tiếp)')\n"
            "        if ferrs:\n"
            "          issues.append(f'{p}: có lỗi công thức Excel ({\", \".join(ferrs)})')\n"
            "      except ImportError:\n"
            "        try:\n"
            "          if '/tmp' not in sys.path: sys.path.append('/tmp')\n"
            "          import vnpt_kit\n"
            "          smap = vnpt_kit.read_xlsx_sheets(p)\n"
            "          info = ', '.join(f\"{s}:{smap[s]['max_row']}r\" for s in list(smap.keys())[:4])\n"
            "          uncached, ferrs = 0, []\n"
            "          for s, sd in list(smap.items())[:6]:\n"
            "            cells = sd.get('cells', {})\n"
            "            for ref in sd.get('formulas', {}):\n"
            "              if cells.get(ref) is None: uncached += 1\n"
            "            for ref, cv in cells.items():\n"
            "              if isinstance(cv, str) and any(tok in cv for tok in ERR_TOKS):\n"
            "                if len(ferrs) < 5: ferrs.append(f'{s}!{ref}:{cv}')\n"
            "          files[-1] += f' sheets(stdlib)=[{info}]'\n"
            "          if uncached:\n"
            "            issues.append(f'{p}: có {uncached} ô công thức chưa có giá trị tính sẵn (cần chạy vnpt_kit.recalc_xlsx hoặc ghi số trực tiếp)')\n"
            "          if ferrs:\n"
            "            issues.append(f'{p}: có lỗi công thức Excel ({\", \".join(ferrs)})')\n"
            "        except Exception:\n"
            "          try:\n"
            "            ns_m = '{http://schemas.openxmlformats.org/spreadsheetml/2006/main}'\n"
            "            with zipfile.ZipFile(p, 'r') as zf:\n"
            "              ws_names = [n for n in sorted(zf.namelist()) if n.startswith('xl/worksheets/sheet') and n.endswith('.xml')]\n"
            "              uncached, ferrs = 0, []\n"
            "              for wn in ws_names[:6]:\n"
            "                root_ws = ET.fromstring(zf.read(wn))\n"
            "                for c_el in root_ws.iter(f'{ns_m}c'):\n"
            "                  f_el = c_el.find(f'{ns_m}f')\n"
            "                  v_el = c_el.find(f'{ns_m}v')\n"
            "                  if f_el is not None and (v_el is None or v_el.text is None): uncached += 1\n"
            "                  if v_el is not None and v_el.text and any(tok in v_el.text for tok in ERR_TOKS):\n"
            "                    if len(ferrs) < 5: ferrs.append(f\"{wn}:{c_el.attrib.get('r','?')}:{v_el.text}\")\n"
            "              files[-1] += f' sheets(zip)={len(ws_names)}'\n"
            "              if uncached: issues.append(f'{p}: có {uncached} ô công thức chưa có giá trị tính sẵn')\n"
            "              if ferrs: issues.append(f'{p}: có lỗi công thức Excel ({\", \".join(ferrs)})')\n"
            "          except Exception as e2: issues.append(f'{p}: XLSX lỗi ({e2})')\n"
            "      except Exception as e: issues.append(f'{p}: XLSX lỗi ({e})')\n"
            "missing_exp = [ep for ep in expected if ep not in found_set]\n"
            "if missing_exp:\n"
            "  issues.append('Thiếu tệp đầu ra yêu cầu: ' + ', '.join(missing_exp[:6]))\n"
            "print('FILES:', ', '.join(files) if files else '(rỗng)')\n"
            "if issues: print('ISSUES:', ' | '.join(issues))\n"
        )
        rc, out, err = await self._exec(env, f"python3 -c {shlex.quote(py)}", timeout_sec=20)
        return out.strip() if rc == 0 else f"check_err: {err or out}"

    async def _probe_resources(self, env: BaseEnvironment) -> dict[str, Any]:
        cmd = (
            "if [ -f /sys/fs/cgroup/cpu.max ]; then "
            "read q p < /sys/fs/cgroup/cpu.max; "
            "if [ \"$q\" != \"max\" ] && [ \"$p\" -gt 0 ] 2>/dev/null; then echo CPU=$(((q + p - 1) / p)); else echo CPU=$(nproc 2>/dev/null || echo 2); fi; "
            "else echo CPU=$(nproc 2>/dev/null || echo 2); fi; "
            "if [ -f /sys/fs/cgroup/memory.max ] && [ -f /sys/fs/cgroup/memory.current ]; then "
            "mmax=$(cat /sys/fs/cgroup/memory.max); mcur=$(cat /sys/fs/cgroup/memory.current); "
            "if [ \"$mmax\" != \"max\" ] && [ \"$mmax\" -gt 0 ] 2>/dev/null; then "
            "echo MEM_TOTAL_KB=$((mmax / 1024)); echo MEM_AVAIL_KB=$(((mmax - mcur) / 1024)); "
            "else awk '/MemTotal:/{print \"MEM_TOTAL_KB=\"$2} /MemAvailable:/{print \"MEM_AVAIL_KB=\"$2}' /proc/meminfo 2>/dev/null || true; fi; "
            "else awk '/MemTotal:/{print \"MEM_TOTAL_KB=\"$2} /MemAvailable:/{print \"MEM_AVAIL_KB=\"$2}' /proc/meminfo 2>/dev/null || true; fi; "
            "awk '{print \"LOAD1=\"$1}' /proc/loadavg 2>/dev/null || true"
        )
        rc, out, _ = await self._exec(env, cmd, timeout_sec=10)
        return parse_resource_probe(out if rc == 0 else "")

    async def _call_llm_v4(
        self,
        client: AsyncOpenAI,
        model: str,
        messages: list[dict[str, Any]],
        *,
        tools: list[dict[str, Any]] | None = None,
        use_pro_effort: bool = False,
        reasoning_effort: str = "low",
        force_tool: bool = False,
        pinned_indices: set[int] | None = None,
    ) -> Any:
        working_messages = messages
        kwargs: dict[str, Any] = {
            "model": model,
            "messages": working_messages,
            "tools": tools if tools is not None else TOOL_SCHEMAS,
            "tool_choice": "required" if force_tool else "auto",
            "temperature": 0,
            "stream": False,
            "max_tokens": 8192 if use_pro_effort else 4096,
            "parallel_tool_calls": True,
        }
        if use_pro_effort and "pro" in model.lower():
            kwargs["reasoning_effort"] = reasoning_effort

        last_exc: Exception | None = None
        max_attempts = len(RATE_LIMIT_BACKOFF_SEC) + 1
        for attempt in range(max_attempts):
            try:
                return await client.chat.completions.create(**kwargs)
            except BadRequestError as e:
                msg = str(e).lower()
                if ("context" in msg or "token" in msg or "length" in msg) and attempt < 2:
                    working_messages = [_copy_message_shallow(m) for m in working_messages]
                    _compact_messages(working_messages, aggressive=True, pinned_indices=set())
                    kwargs["messages"] = working_messages
                    last_exc = e
                    continue
                raise
            except (RateLimitError, InternalServerError, APIConnectionError) as e:
                last_exc = e
                if isinstance(e, InternalServerError) and "cannot identify image" in str(e).lower():
                    working_messages = [_copy_message_shallow(m) for m in working_messages]
                    _strip_last_image(working_messages)
                    kwargs["messages"] = working_messages
                if attempt >= max_attempts - 1:
                    raise
                delay = RATE_LIMIT_BACKOFF_SEC[attempt] if isinstance(e, RateLimitError) else (1.5 * (2 ** min(attempt, 3)))
                await asyncio.sleep(delay + random.uniform(0.2, 1.0))
            except APIStatusError as e:
                last_exc = e
                if e.status_code in (429, 500, 502, 503, 504) and attempt < max_attempts - 1:
                    delay = RATE_LIMIT_BACKOFF_SEC[attempt] if e.status_code == 429 else (1.5 * (2 ** min(attempt, 3)))
                    await asyncio.sleep(delay + random.uniform(0.2, 1.0))
                    continue
                raise
            except APIError as e:
                last_exc = e
                if attempt >= 2:
                    raise
                await asyncio.sleep(2.0)
        assert last_exc is not None
        raise last_exc

    async def _llm_summarize_text(
        self,
        client: AsyncOpenAI,
        model: str,
        path: str,
        text: str,
        instruction: str,
        query: str | None,
        cache: dict[tuple[str, int, str, str], str] | None = None,
        *,
        remaining_sec: float = 120.0,
    ) -> tuple[str, int, int]:
        """Semantic extraction via chunked LLM calls with bounded timeouts, retry/backoff, and caching."""
        if len((text or "").strip()) <= 6000:
            return f"[Toàn văn tệp ngắn ({len(text)} ký tự) — trả nguyên văn để giữ đủ quy định/con số.]\n{text.strip()}", 0, 0
        focus = query.strip() if query else instruction[:400]
        edge_hash = hashlib.sha1((text[:500] + text[-500:]).encode("utf-8", "ignore")).hexdigest()[:12]
        cache_key = (path, len(text), focus, edge_hash)
        if cache is not None and cache_key in cache:
            return cache[cache_key], 0, 0

        chunk_size = 24000
        overlap = 1000
        chunks: list[str] = []
        pos = 0
        while pos < len(text) and len(chunks) < 4:
            chunks.append(text[pos: pos + chunk_size])
            if pos + chunk_size >= len(text):
                break
            pos += chunk_size - overlap
        truncated_note = (
            f"\n(Lưu ý: tài liệu dài {len(text)} ký tự, đã trích từ {pos + chunk_size if len(chunks) == 4 else len(text)} ký tự đầu — dùng `query` nếu cần kiểm phần sau.)"
            if len(text) > chunk_size * 4
            else ""
        )

        t_sum_start = time.monotonic()

        async def _call_once(prompt: str) -> tuple[str, int, int]:
            last_exc: Exception | None = None
            max_attempts = min(3, len(RATE_LIMIT_BACKOFF_SEC) + 1)
            for attempt in range(max_attempts):
                rem_left = max(5.0, remaining_sec - (time.monotonic() - t_sum_start))
                call_timeout = min(40.0, rem_left)
                try:
                    resp = await asyncio.wait_for(
                        client.chat.completions.create(
                            model=model,
                            messages=[{"role": "user", "content": prompt}],
                            temperature=0,
                            stream=False,
                            max_tokens=2048,
                        ),
                        timeout=call_timeout,
                    )
                    content = (resp.choices[0].message.content or "").strip()
                    usage = getattr(resp, "usage", None)
                    return (
                        content,
                        int(getattr(usage, "prompt_tokens", 0) or 0),
                        int(getattr(usage, "completion_tokens", 0) or 0),
                    )
                except asyncio.TimeoutError as e:
                    last_exc = e
                    break
                except (RateLimitError, InternalServerError, APIConnectionError) as e:
                    last_exc = e
                    if attempt >= max_attempts - 1:
                        break
                    delay = RATE_LIMIT_BACKOFF_SEC[attempt] if isinstance(e, RateLimitError) else (1.5 * (2 ** min(attempt, 3)))
                    await asyncio.sleep(min(delay + random.uniform(0.2, 1.0), max(0.5, remaining_sec - (time.monotonic() - t_sum_start))))
                except APIStatusError as e:
                    last_exc = e
                    if e.status_code in (429, 500, 502, 503, 504) and attempt < max_attempts - 1:
                        delay = RATE_LIMIT_BACKOFF_SEC[attempt] if e.status_code == 429 else (1.5 * (2 ** min(attempt, 3)))
                        await asyncio.sleep(min(delay + random.uniform(0.2, 1.0), max(0.5, remaining_sec - (time.monotonic() - t_sum_start))))
                        continue
                    break
            raise last_exc if last_exc is not None else RuntimeError("summarize failed")

        total_pt = 0
        total_ct = 0
        parts: list[str] = []
        for idx, ch in enumerate(chunks, 1):
            if idx > 1 and (remaining_sec - (time.monotonic() - t_sum_start)) < 8.0:
                parts.append(f"(Dừng tóm tắt ở phần {idx}/{len(chunks)} do sát ngưỡng thời gian.)")
                break
            label = f"phần {idx}/{len(chunks)}" if len(chunks) > 1 else "toàn văn"
            prompt = (
                f"Trích xuất đầy đủ và chính xác các quy định, con số, điều kiện ngoại lệ, định dạng đầu ra "
                f"và mốc thời gian quan trọng trong `{path}` ({label}) liên quan tới yêu cầu:\n{focus}\n\n"
                f"Trả lời ngắn gọn dạng gạch đầu dòng, giữ nguyên mã hiệu và con số gốc. "
                f"Không suy diễn thêm ngoài văn bản:\n\n{ch}"
            )
            try:
                c_txt, pt, ct = await _call_once(prompt)
            except asyncio.TimeoutError:
                parts.append(f"(Timeout tóm tắt {label} — dùng `read_file(..., query=...)` để đọc trực tiếp.)")
                break
            total_pt += pt
            total_ct += ct
            if c_txt:
                parts.append(c_txt)
        merged = "\n".join(parts).strip() + truncated_note
        if not merged:
            merged = "(Không trích xuất được nội dung tóm tắt — hãy dùng `query` hoặc đọc trực tiếp theo dòng.)"
        if cache is not None and "Timeout tóm tắt" not in merged:
            cache[cache_key] = merged
        return merged, total_pt, total_ct

    async def _unified_read_file(
        self,
        env: BaseEnvironment,
        client: AsyncOpenAI,
        summary_model: str,
        instruction: str,
        args: dict[str, Any],
        failed_pdf_paths: set[str],
        summary_cache: dict[tuple[str, int, str, str], str] | None = None,
        *,
        remaining_sec: float = 120.0,
    ) -> tuple[str, list[tuple[str, str]], bool, int, int]:
        """Single read_file handling images, PDFs (with OCR fallback), Word (.docx), Excel, JSON, CSV, XML, and text."""
        p = str(args.get("path", "")).strip()
        p_l = p.lower()
        sline = max(1, _safe_int(args.get("start_line"), 1))
        mlines = max(1, min(_safe_int(args.get("max_lines"), 400), 800))
        sheet = args.get("sheet")
        query = str(args.get("query") or "").strip() or None
        summarize = bool(args.get("summarize", False))
        p_start = max(1, _safe_int(args.get("page_start"), 1))
        p_end = max(p_start, min(_safe_int(args.get("page_end"), p_start + 4), p_start + 19))

        # 1. Images -> vision attachment directly
        if p_l.endswith(BINARY_IMAGE_EXTS):
            data_url, info = await self._read_image_data_url(env, p, max_dim=1280)
            imgs = [(p, data_url)] if data_url else []
            return info, imgs, bool(data_url), 0, 0

        # 2. Excel (.xlsx/.xls) -> structured inspection (+ formula cache check + optional query)
        if p_l.endswith(BINARY_SHEET_EXTS):
            py = build_excel_inspect_py(p, str(sheet) if sheet else None, sline, mlines, query)
            rc, out, err = await self._exec(env, f"python3 -c {shlex.quote(py)}", timeout_sec=25)
            txt = _truncate(out if rc == 0 else f"Lỗi đọc Excel (rc={rc}): {err or out}")
            return txt, [], (rc == 0), 0, 0

        # 3. Word (.docx) -> stdlib XML paragraph + table extractor
        if p_l.endswith(".docx"):
            py = build_docx_inspect_py(p, sline, mlines, query)
            rc, out, err = await self._exec(env, f"python3 -c {shlex.quote(py)}", timeout_sec=20)
            if rc != 0:
                return f"Lỗi đọc .docx (rc={rc}): {err or out}", [], False, 0, 0
            if summarize and len(out) > 1200:
                summary, pt, ct = await self._llm_summarize_text(
                    client, summary_model, p, out, instruction, query, summary_cache, remaining_sec=remaining_sec,
                )
                return f"[TÓM TẮT NGỮ NGHĨA `{p}`]\n{summary}", [], True, pt, ct
            return _truncate(out), [], True, 0, 0

        # 4. PDF -> text extraction with total page info + unique-dir OCR fallback
        if p_l.endswith(".pdf"):
            pdf_key = p_l
            raw_text = ""
            total_pages: int | None = None
            rc_info, out_info, _ = await self._exec(env, f"pdfinfo {shlex.quote(p)} 2>/dev/null || true", timeout_sec=8)
            if rc_info == 0 and out_info:
                m_pg = re.search(r"^Pages:\s*(\d+)", out_info, re.MULTILINE)
                if m_pg:
                    total_pages = int(m_pg.group(1))
            pg_note = f"/{total_pages}" if total_pages else ""

            need_ocr = pdf_key in failed_pdf_paths
            if not need_ocr:
                rc, out, _ = await self._exec(
                    env,
                    f"pdftotext -layout -f {p_start} -l {p_end} {shlex.quote(p)} -",
                    timeout_sec=15,
                )
                if rc == 124:
                    failed_pdf_paths.add(pdf_key)
                    need_ocr = True
                elif rc == 0:
                    raw_text = out.strip()
                    if len(raw_text) < 40:
                        need_ocr = True
                else:
                    need_ocr = True

            if need_ocr:
                ocr_end = min(p_end, p_start + 2)
                if total_pages:
                    ocr_end = min(ocr_end, total_pages)
                ocr_dir = f"/tmp/vnpt_pdf_{uuid.uuid4().hex[:8]}"
                prefix = f"{ocr_dir}/p"
                rc_r, _, err_r = await self._exec(
                    env,
                    f"mkdir -p {ocr_dir} && pdftoppm -png -r 110 -f {p_start} -l {ocr_end} {shlex.quote(p)} {prefix} && ls -1 {prefix}*.png 2>/dev/null || true",
                    timeout_sec=25,
                )
                _, ls_png, _ = await self._exec(env, f"ls -1 {prefix}*.png 2>/dev/null || true", timeout_sec=10)
                pngs = [ln.strip() for ln in ls_png.splitlines() if ln.strip().endswith(".png")][:3]
                imgs: list[tuple[str, str]] = []
                notes: list[str] = []
                for png in pngs:
                    du, inf = await self._read_image_data_url(env, png, max_dim=1280)
                    if du:
                        imgs.append((png, du))
                    notes.append(inf)
                if imgs:
                    more_note = f" (tổng {total_pages} trang — truyền `page_start={ocr_end + 1}` để xem tiếp)" if (total_pages and ocr_end < total_pages) else ""
                    return (
                        f"PDF `{p}` không trích được text (scan/nặng) — đã tự chuyển trang {p_start}–{ocr_end}{pg_note} sang ảnh để đọc trực tiếp{more_note}:\n"
                        + "\n".join(notes),
                        imgs,
                        True,
                        0,
                        0,
                    )
                return f"Không đọc được PDF `{p}` (text rỗng/timeout và pdftoppm lỗi rc={rc_r}: {err_r[:200]}).", [], False, 0, 0

            disp_end = min(p_end, total_pages) if total_pages else p_end
            more_pg = f" — còn trang {p_end + 1}–{total_pages}" if (total_pages and p_end < total_pages) else ""
            if summarize and len(raw_text) > 1200:
                summary, pt, ct = await self._llm_summarize_text(
                    client, summary_model, p, raw_text, instruction, query, summary_cache, remaining_sec=remaining_sec,
                )
                return (
                    f"[TÓM TẮT NGỮ NGHĨA `{p}` trang {p_start}–{disp_end}{pg_note} ({len(raw_text)} ký tự gốc){more_pg}]\n{summary}\n"
                    "(Lưu ý: dùng `query` trên tệp gốc để kiểm chứng lại con số hoặc điều kiện biên trước khi chốt kết quả.)",
                    [],
                    True,
                    pt,
                    ct,
                )
            if query:
                ql = query.lower()
                lines = raw_text.splitlines()
                hits = [f"L{i+1}: {ln}" for i, ln in enumerate(lines) if ql in ln.lower()][:60]
                mode_note = ""
                if not hits:
                    toks = list(dict.fromkeys(t for t in re.split(r"[\s,;:|]+", ql) if len(t) >= 2))
                    if len(toks) > 1:
                        scored = [(sum(1 for t in toks if t in ln.lower()), i, ln) for i, ln in enumerate(lines)]
                        scored = [x for x in scored if x[0] > 0]
                        scored.sort(key=lambda x: (-x[0], x[1]))
                        min_sc = 2 if len(toks) >= 3 and any(x[0] >= 2 for x in scored) else 1
                        hits = [f"L{i+1} (+{sc}): {ln}" for sc, i, ln in scored if sc >= min_sc][:60]
                        mode_note = f" MODE=MULTI_TOKEN tokens={toks[:10]}"
                return f"PDF `{p}` (trang {p_start}–{disp_end}{pg_note}{more_pg}) QUERY={query!r}{mode_note} HITS={len(hits)}:\n" + "\n".join(hits), [], True, 0, 0
            return _truncate(f"PDF `{p}` (trang {p_start}–{disp_end}{pg_note}{more_pg}, {len(raw_text)} ký tự):\n{raw_text}"), [], True, 0, 0

        # 5. Text / code / CSV / JSON / XML
        if query:
            py = build_text_query_py(p, query)
            rc, out, err = await self._exec(env, f"python3 -c {shlex.quote(py)}", timeout_sec=20)
            return _truncate(out if rc == 0 else f"Lỗi tìm trong tệp (rc={rc}): {err or out}"), [], (rc == 0), 0, 0

        if summarize:
            py_s = (
                f"raw=open({p!r}, 'rb').read(120000); txt=None\n"
                "for enc in ('utf-8-sig','utf-8','cp1258','cp1252'):\n"
                "  try: txt=raw.decode(enc); break\n"
                "  except UnicodeDecodeError: pass\n"
                "print(txt if txt is not None else raw.decode('utf-8','replace'))"
            )
            rc, out, err = await self._exec(
                env,
                f"python3 -c {shlex.quote(py_s)}",
                timeout_sec=15,
            )
            if rc != 0:
                return f"Lỗi đọc tệp (rc={rc}): {err or out}", [], False, 0, 0
            summary, pt, ct = await self._llm_summarize_text(
                client, summary_model, p, out, instruction, query, summary_cache, remaining_sec=remaining_sec,
            )
            return f"[TÓM TẮT NGỮ NGHĨA `{p}`]\n{summary}", [], True, pt, ct

        if p_l.endswith(".json") and sline == 1:
            py_j = (
                f"import json, os; p={p!r}; sz=os.path.getsize(p)\n"
                "if sz > 12000:\n"
                "  d=json.load(open(p,encoding='utf-8-sig',errors='replace'))\n"
                "  if isinstance(d, list):\n"
                "    print(f'JSON list len={len(d)} size={sz}B sample={json.dumps(d[:3], ensure_ascii=False)[:1800]}')\n"
                "  elif isinstance(d, dict):\n"
                "    print(f'JSON dict keys={list(d.keys())[:30]} size={sz}B')\n"
                "    print(json.dumps({k:d[k] for k in list(d.keys())[:5]}, ensure_ascii=False)[:2200])\n"
                "else:\n"
                "  txt=open(p,encoding='utf-8-sig',errors='replace').read()\n"
                "  print(f'JSON size={sz}B\\n{txt}')\n"
            )
            rc, out, err = await self._exec(env, f"python3 -c {shlex.quote(py_j)}", timeout_sec=15)
            if rc == 0:
                return _truncate(out), [], True, 0, 0

        py = build_text_read_py(p, sline, mlines)
        rc, out, err = await self._exec(env, f"python3 -c {shlex.quote(py)}", timeout_sec=20)
        return _truncate(out if rc == 0 else f"Lỗi đọc tệp (rc={rc}): {err or out}"), [], (rc == 0), 0, 0

    async def _start_bg_job(
        self,
        env: BaseEnvironment,
        bg_jobs: dict[str, dict[str, Any]],
        job_counter: int,
        command: str,
        label: str,
        mem_mb_est: int,
    ) -> tuple[bool, str, str | None]:
        running = sum(1 for j in bg_jobs.values() if j["status"] == "running")
        probe = await self._probe_resources(env)
        ok, reason = can_spawn_job(probe, running, mem_mb_est=mem_mb_est)
        if not ok:
            return False, f"DEFERRED_RESOURCE_BUSY: {reason} Chờ tác vụ nền xong hoặc kiểm tra `check_jobs`.", None

        jid = f"j{job_counter}"
        out_p = f"{JOB_DIR}/{jid}.out"
        rc_p = f"{JOB_DIR}/{jid}.rc"
        pid_p = f"{JOB_DIR}/{jid}.pid"
        wrapped = f"({command}); r=$?; echo $r > {shlex.quote(rc_p)}.tmp && mv {shlex.quote(rc_p)}.tmp {shlex.quote(rc_p)}"
        spawn = (
            f"mkdir -p {JOB_DIR} && "
            f"setsid sh -c {shlex.quote(wrapped)} > {shlex.quote(out_p)} 2>&1 < /dev/null & "
            f"echo $! | tee {shlex.quote(pid_p)}"
        )
        rc, out, err = await self._exec(env, spawn, timeout_sec=15)
        pid = out.strip().splitlines()[-1].strip() if out.strip() else ""
        if rc != 0 or not pid.isdigit():
            return False, f"Lỗi khởi chạy tác vụ nền (rc={rc}): {(out + err)[:300]}", None

        bg_jobs[jid] = {
            "id": jid,
            "pid": pid,
            "label": label[:40],
            "status": "running",
            "started_at": time.monotonic(),
            "rc": None,
            "out_path": out_p,
            "rc_path": rc_p,
            "pid_path": pid_p,
        }
        return True, f"JOB_STARTED id={jid} pid={pid} log={out_p} ({reason}). Bạn có thể tiếp tục làm việc khác; kết quả sẽ tự báo khi xong.", jid

    async def _poll_bg_jobs(
        self,
        env: BaseEnvironment,
        bg_jobs: dict[str, dict[str, Any]],
        *,
        tail_lines: int = 30,
    ) -> list[dict[str, Any]]:
        running = [j for j in bg_jobs.values() if j["status"] == "running"]
        if not running:
            return []
        checks = []
        for j in running:
            jid, pid, rcp, outp = j["id"], j["pid"], shlex.quote(j["rc_path"]), shlex.quote(j["out_path"])
            checks.append(
                f"if [ -f {rcp} ]; then echo 'DONE|{jid}|'$(cat {rcp}); tail -n {tail_lines} {outp} 2>/dev/null; echo '___VNPT_JOB_END___'; "
                f"elif ! kill -0 {shlex.quote(pid)} 2>/dev/null; then echo 'DONE|{jid}|-1'; tail -n {tail_lines} {outp} 2>/dev/null; echo '___VNPT_JOB_END___'; "
                f"else echo 'RUN|{jid}'; fi"
            )
        rc, out, _ = await self._exec(env, "\n".join(checks), timeout_sec=10)
        if rc != 0:
            return []
        finished: list[dict[str, Any]] = []
        lines = out.splitlines()
        i = 0
        while i < len(lines):
            ln = lines[i]
            if ln.startswith("DONE|"):
                parts = ln.split("|", 2)
                if len(parts) >= 3 and parts[1] in bg_jobs:
                    j = bg_jobs[parts[1]]
                    j["status"] = "done"
                    j["rc"] = parts[2].strip()
                    j["duration_s"] = time.monotonic() - j["started_at"]
                    tail_buf: list[str] = []
                    i += 1
                    while i < len(lines) and lines[i] != "___VNPT_JOB_END___" and not lines[i].startswith(("DONE|", "RUN|")):
                        tail_buf.append(lines[i])
                        i += 1
                    j["tail"] = "\n".join(tail_buf)
                    finished.append(j)
                    if i < len(lines) and lines[i] == "___VNPT_JOB_END___":
                        i += 1
                    continue
            i += 1
        return finished

    async def _cleanup_bg_jobs(self, env: BaseEnvironment, bg_jobs: dict[str, dict[str, Any]]) -> None:
        pids = [j["pid"] for j in bg_jobs.values() if j["status"] == "running" and str(j["pid"]).isdigit()]
        if not pids:
            return
        kills = " ; ".join(f"kill -TERM -{p} 2>/dev/null || kill -TERM {p} 2>/dev/null || true" for p in pids)
        await self._exec(env, kills, timeout_sec=8)
        for j in bg_jobs.values():
            if j["status"] == "running":
                j["status"] = "killed"

    async def _run_parallel(
        self,
        env: BaseEnvironment,
        commands: list[str],
        timeout_sec: int,
        *,
        step_idx: int = 0,
        ws_index: WorkspaceIndex | None = None,
        failed_pdf_paths: set[str] | None = None,
        global_pdf_tripped: bool = False,
        completed_mutation_fps: set[str] | None = None,
        uncertain_mutation_fps: set[str] | None = None,
        overflow_counter: list[int] | None = None,
    ) -> str:
        probe = await self._probe_resources(env)
        max_c = min(4, max(2, int(probe.get("cpu_count", 2))))
        if int(probe.get("mem_avail_mb", 1024)) < 512:
            max_c = 1
        cmds = [str(c) for c in commands[:4] if str(c).strip()]
        if not cmds:
            return "Không có lệnh hợp lệ trong `commands`."
        sem = asyncio.Semaphore(max_c)
        fpdf = failed_pdf_paths if failed_pdf_paths is not None else set()
        cmut = completed_mutation_fps if completed_mutation_fps is not None else set()
        umut = uncertain_mutation_fps if uncertain_mutation_fps is not None else set()

        async def _one(idx: int, cmd: str) -> str:
            blocked, mut_fp = _check_bash_guards(cmd, fpdf, global_pdf_tripped, cmut, umut)
            if blocked:
                return f"--- [{idx}] BLOCKED ---\n{blocked}"
            async with sem:
                rc, out, err = await self._exec(env, cmd, timeout_sec=timeout_sec)
                body = (out + (f"\n[STDERR]\n{err}" if err else "")).strip() or "(empty output)"
                soft_err = _is_soft_html_or_api_error(rc, body)
                cmd_l = cmd.lower()
                if rc == 124 and any(kw in cmd_l for kw in PDF_EXTRACT_KEYWORDS):
                    pdfs = _extract_pdf_paths(cmd)
                    fpdf.update(pdfs)
                if any(kw in cmd_l for kw in MUTATION_KEYWORDS) and rc == 0 and not soft_err:
                    if ws_index is not None:
                        ws_index.record_mutation(step_idx, cmd, rc, body)
                    if mut_fp:
                        cmut.add(mut_fp)
                        umut.discard(mut_fp)
                elif mut_fp and rc == 124:
                    umut.add(mut_fp)
                elif rc == 0 and not mut_fp and HTTP_READ_RE.search(cmd) and umut:
                    umut.clear()
                extra_p = _error_hint(body)
                if ws_index is not None and ("filenotfounderror" in body.lower() or "no such file or directory" in body.lower()):
                    extra_p += ws_index.suggest_similar_paths(body)
                shown = body
                if len(body) > 1800:
                    if overflow_counter is not None and "/tmp/work/outputs/cmd_" not in cmd:
                        overflow_counter[0] += 1
                        ov_path = f"/tmp/work/outputs/cmd_{overflow_counter[0]}.txt"
                        trunc_note = f" (đã cắt {MAX_SAVED_OUTPUT_CHARS}/{len(body)} ký tự)" if len(body) > MAX_SAVED_OUTPUT_CHARS else ""
                        await self._upload_text(env, ov_path, body[:MAX_SAVED_OUTPUT_CHARS])
                        if ws_index is not None:
                            ws_index.record_overflow(ov_path, len(body))
                        shown = _truncate(body, 1800) + f"\n(Bản đầy đủ{trunc_note} tại {ov_path} — dùng `read_file`/`query`, KHÔNG `cat`.)"
                    else:
                        shown = _truncate(body, 1800)
                if ws_index is not None:
                    ws_index.record_action(step_idx, f"par[{idx}] rc={rc} {cmd[:24]} => {_result_gist(body, 36)}")
                return f"--- [{idx}] rc={rc} ---\n{shown}{extra_p}"

        results = await asyncio.gather(*(_one(i + 1, c) for i, c in enumerate(cmds)))
        return f"PARALLEL_DONE count={len(cmds)} concurrency={max_c}\n" + "\n".join(results)

    async def _probe_web_apis(self, env: BaseEnvironment, hosts: list[str]) -> str:
        """One-shot zero-token API discovery across all local web/biz-app hosts (with or without /app/.session)."""
        local_hosts = [h for h in hosts if h.endswith(".local") and "gui" not in h.lower()][:4]
        if not local_hosts:
            return ""
        hosts_json = json.dumps(local_hosts, ensure_ascii=False)
        py = (
            "import json, os, re, urllib.request\n"
            "ck = ''\n"
            "if os.path.exists('/app/.session'):\n"
            "  ck = open('/app/.session', encoding='utf-8', errors='replace').read().strip()\n"
            "ck_lbl = '/app/.session' if ck else 'none'\n"
            f"hosts = json.loads({hosts_json!r})\n"
            "hdr = {'Cookie': ck} if ck else {}\n"
            "for h in hosts:\n"
            "  for port in (8080, 80, 8000):\n"
            "    base = f'http://{h}:{port}' if port != 80 else f'http://{h}'\n"
            "    try:\n"
            "      req = urllib.request.Request(base + '/', headers=hdr)\n"
            "      with urllib.request.urlopen(req, timeout=3) as r:\n"
            "        html = r.read().decode('utf-8', 'replace')\n"
            "      if r.status >= 400: continue\n"
            "      srcs = re.findall(r'src=[\"\']([^\"\']+\\.js[^\"\']*)[\"\']', html)\n"
            "      eps = set(re.findall(r'/api/[A-Za-z0-9_/{}/\\-]+', html))\n"
            "      methods = set()\n"
            "      for src in srcs[:4]:\n"
            "        js_url = src if src.startswith('http') else base + (src if src.startswith('/') else '/' + src)\n"
            "        try:\n"
            "          r2 = urllib.request.urlopen(urllib.request.Request(js_url, headers=hdr), timeout=4)\n"
            "          js = r2.read().decode('utf-8', 'replace')\n"
            "          for m in re.findall(r'/api/[A-Za-z0-9_/{}/\\-]+', js):\n"
            "            if not m.endswith('...'): eps.add(m.rstrip('/'))\n"
            "          for mt in re.findall(r'method\\s*:\\s*[\"\'](GET|POST|PUT|PATCH|DELETE)[\"\']', js, re.I):\n"
            "            methods.add(mt.upper())\n"
            "        except Exception: pass\n"
            "      if eps:\n"
            "        ep_list = sorted(eps)[:35]\n"
            "        print(f'BASE={base} COOKIE_FILE={ck_lbl} METHODS={\",\".join(sorted(methods) or [\"GET\",\"POST\"])}')\n"
            "        print('ENDPOINTS=' + ', '.join(ep_list))\n"
            "        break\n"
            "      links = sorted({m.split('#')[0] for m in re.findall(r'href=[\"\'](/[^\"\'\\s>]+)[\"\']', html) if not re.search(r'\\.(?:css|js|png|jpg|jpeg|svg|ico|woff2?|ttf)(?:\\?|$)', m, re.I)})[:25]\n"
            "      forms = sorted(set(re.findall(r'<form[^>]*action=[\"\']([^\"\'\\s>]+)[\"\']', html, re.I)))[:10]\n"
            "      if links or forms:\n"
            "        print(f'BASE={base} COOKIE_FILE={ck_lbl} TYPE=HTML')\n"
            "        if links: print('ROUTES=' + ', '.join(links))\n"
            "        if forms: print('FORMS=' + ', '.join(forms))\n"
            "        break\n"
            "    except Exception: continue\n"
        )
        rc, out, _ = await self._exec(env, f"python3 -c {shlex.quote(py)}", timeout_sec=14)
        if rc != 0 or not out.strip():
            return ""
        return out.strip()[:1800]

    async def _exec_python(
        self,
        env: BaseEnvironment,
        args: dict[str, Any],
        *,
        remaining_sec: float,
        finalize_mode: bool,
        step_idx: int,
        cmd_counter: int,
        ws_index: WorkspaceIndex,
        recent_sigs: list[str],
        mutations_line_count: int = 0,
        failed_pdf_paths: set[str] | None = None,
        global_pdf_tripped: bool = False,
    ) -> tuple[str, bool, bool, int, int]:
        """Upload & execute a Python script in one container call with host syntax check and output/mutation footer.

        Returns: (tool_text, ok, noise_this, new_cmd_counter, new_mutations_line_count)
        """
        code = str(args.get("code") or "")
        save_as = str(args.get("save_as") or "/tmp/solve.py").strip() or "/tmp/solve.py"
        if await self._is_protected_in_container(env, save_as):
            return (
                f"CHẶN GHI TỆP GỐC (g.gate): `{save_as}` nằm trong thư mục dữ liệu gốc được bảo vệ.",
                False,
                True,
                cmd_counter,
                mutations_line_count,
            )
        py_blk = _check_python_guards(code, failed_pdf_paths or set(), global_pdf_tripped)
        if py_blk:
            ws_index.record_action(step_idx, "exec_python blocked (guard)")
            return py_blk, False, True, cmd_counter, mutations_line_count
        syn_path = save_as if save_as.lower().endswith(".py") else f"{save_as}.py"
        syn_err = _check_py_syntax(syn_path, code)
        if syn_err:
            ws_index.record_action(step_idx, f"exec_python {os.path.basename(save_as)} => SYNTAX_ERR")
            return syn_err, False, True, cmd_counter, mutations_line_count

        await self._upload_text(env, save_as, code)
        nbytes = len(code.encode("utf-8"))
        ws_index.record_file(save_as, f"{nbytes}B, bước {step_idx}")
        _bname = os.path.basename(save_as)
        recent_sigs[:] = [s for s in recent_sigs if save_as not in s and (len(_bname) < 4 or _bname not in s)]

        cmd_counter += 1
        cap = 15 if finalize_mode else 60
        tsec = _cap_timeout(args.get("timeout_sec"), remaining_sec, default=min(45, cap), hard_cap=cap)
        sentinel = "___VNPT_EXEC_META___"
        start_ln = max(1, mutations_line_count + 1)
        run_cmd = (
            f"PYTHONPATH=/tmp python3 {shlex.quote(save_as)}; __rc=$?; "
            f"printf '\\n{sentinel}\\nRC=%s\\n' \"$__rc\"; "
            "find /app/output -type f -printf '%p (%sB)\\n' 2>/dev/null | sort | head -n 12 | sed 's/^/OUT=/'; "
            f"if [ -f /tmp/work/writes.jsonl ]; then tail -n +{start_ln} /tmp/work/writes.jsonl 2>/dev/null | head -n 50 | sed 's/^/MUT=/'; fi; "
            "exit \"$__rc\""
        )
        rc, out, err = await self._exec(env, run_cmd, timeout_sec=tsec)

        out_files: list[str] = []
        new_mut_lines: list[str] = []
        body_out = out
        if sentinel in out:
            head, meta = out.rsplit(sentinel, 1)
            body_out = head.rstrip("\n")
            for ln in meta.splitlines():
                if ln.startswith("OUT="):
                    out_files.append(ln[4:].strip())
                elif ln.startswith("MUT="):
                    ml = ln[4:].strip()
                    if ml:
                        new_mut_lines.append(ml)

        if out_files:
            real_out_paths = [x.split(" (", 1)[0].strip() for x in out_files if x.strip()]
            ws_index.sync_real_files(real_out_paths, step_idx)

        new_mut_count = mutations_line_count
        receipt_block = ""
        if new_mut_lines:
            new_mut_count += len(new_mut_lines)
            raw_mut = "\n".join(new_mut_lines)
            receipt_block = format_mutation_receipts(raw_mut)
            for ml in new_mut_lines:
                try:
                    rec = json.loads(ml)
                    st = rec.get("status")
                    if isinstance(st, int) and 200 <= st < 400:
                        ws_index.record_mutation(step_idx, f"{rec.get('method', 'POST')} {rec.get('url', '')}", 0)
                except ValueError:
                    pass

        combined = body_out + (f"\n[STDERR]\n{err}" if err else "")
        if rc == 124 and failed_pdf_paths is not None and any(kw in code.lower() for kw in PDF_EXTRACT_KEYWORDS):
            pdfs_py = _extract_pdf_paths(code)
            if pdfs_py:
                failed_pdf_paths.update(pdfs_py)
        soft_err = _is_soft_html_or_api_error(rc, combined)
        if len(combined) > MAX_TOOL_OUT_CHARS:
            overflow_path = f"/tmp/work/outputs/cmd_{cmd_counter}.txt"
            trunc_tail = f" (đã cắt {MAX_SAVED_OUTPUT_CHARS}/{len(combined)} ký tự)" if len(combined) > MAX_SAVED_OUTPUT_CHARS else ""
            await self._upload_text(env, overflow_path, combined[:MAX_SAVED_OUTPUT_CHARS])
            ws_index.record_overflow(overflow_path, len(combined))
            combined_shown = (
                _truncate(combined)
                + f"\n(Bản đầy đủ{trunc_tail} tại {overflow_path} — dùng `read_file`/`query`, KHÔNG `cat`.)"
            )
        else:
            combined_shown = combined.strip() or "(empty output)"

        tool_text = f"exit_code={rc} (script={save_as}, {nbytes}B)\n{combined_shown}"
        if out_files:
            tool_text += "\n[Đầu ra /app/output]: " + ", ".join(out_files[:8])
        if receipt_block:
            tool_text += f"\n{receipt_block}"
        tool_text += _error_hint(combined)
        if "filenotfounderror" in combined.lower() or "no such file or directory" in combined.lower():
            tool_text += ws_index.file_hint()
            tool_text += ws_index.suggest_similar_paths(combined)

        ok = (rc == 0) and not soft_err
        ws_index.record_action(step_idx, f"exec_python {os.path.basename(save_as)} rc={rc} => {_result_gist(combined, 40)}")
        return tool_text, ok, (not ok), cmd_counter, new_mut_count

    async def _extract_vision(
        self,
        env: BaseEnvironment,
        client: AsyncOpenAI,
        models: dict[str, str],
        args: dict[str, Any],
        *,
        remaining_sec: float,
        vision_cache: dict[tuple[str, int, int, bool, str], tuple[str, str]],
        ws_index: WorkspaceIndex | None = None,
        ocr_file_index: dict[tuple[str, int, int], tuple[bool, str, str]] | None = None,
        reocr_counts: dict[tuple[str, int, int], int] | None = None,
        read_file_cache: dict[tuple[Any, ...], tuple[int, str, bool]] | None = None,
    ) -> tuple[str, bool, int, int]:
        """Batch parallel OCR/vision extraction with (path, size, mtime, hp, prompt_hash) caching and /tmp/work/ocr/ persistence."""
        raw_paths = args.get("paths")
        paths = [str(p).strip() for p in raw_paths if isinstance(p, str) and str(p).strip()] if isinstance(raw_paths, list) else []
        if not paths:
            return "Lỗi `extract_vision`: danh sách `paths` rỗng.", False, 0, 0
        prompt_extra = str(args.get("prompt") or "").strip()
        p_start = max(1, _safe_int(args.get("page_start"), 1))
        p_end = max(p_start, _safe_int(args.get("page_end"), p_start + 7))
        high_precision = bool(args.get("high_precision", True))
        force_reocr = bool(args.get("force_reocr", False))
        prompt_hash = hashlib.sha1(prompt_extra.encode("utf-8", "ignore")).hexdigest()[:8] if prompt_extra else "default"
        max_items = 6 if high_precision else 12

        stat_py = (
            "import json, os\n"
            f"paths = json.loads({json.dumps(paths, ensure_ascii=False)!r})\n"
            "res = {}\n"
            "for p in paths:\n"
            "  if os.path.isfile(p):\n"
            "    st = os.stat(p)\n"
            "    res[p] = [int(st.st_size), int(st.st_mtime)]\n"
            "print(json.dumps(res))\n"
        )
        src_stats: dict[str, tuple[int, int]] = {}
        rc_st, out_st, _ = await self._exec(env, f"python3 -c {shlex.quote(stat_py)}", timeout_sec=10)
        if rc_st == 0 and out_st.strip():
            try:
                parsed = json.loads(out_st.strip().splitlines()[-1])
                if isinstance(parsed, dict):
                    for k, v in parsed.items():
                        if isinstance(v, list) and len(v) == 2:
                            src_stats[k] = (int(v[0]), int(v[1]))
            except ValueError:
                pass

        items: list[tuple[str, str, tuple[str, int, int, bool, str]]] = []
        text_blocks: list[str] = []
        errors: list[str] = []
        skipped_paths: list[str] = []
        capped_note = ""
        for idx_p, p in enumerate(paths):
            if len(items) >= max_items:
                skipped_paths.extend(paths[idx_p:])
                break
            if p not in src_stats:
                errors.append(f"=== {p} ===\n(Không tìm thấy tệp `{p}` trong container.)")
                continue
            sz, mtime = src_stats[p]
            if p.lower().endswith(".pdf"):
                rem_slots = max_items - len(items)
                eff_end = min(p_end, p_start + rem_slots - 1)
                rc_inf, out_inf, _ = await self._exec(
                    env,
                    f"pdfinfo {shlex.quote(p)} 2>/dev/null | awk '/^Pages:/{{print $2}}' || true",
                    timeout_sec=8,
                )
                if rc_inf == 0 and (out_inf or "").strip().isdigit():
                    total_pg = int(out_inf.strip())
                    if total_pg > 0:
                        if p_start > total_pg:
                            continue
                        eff_end = min(eff_end, total_pg)
                scan_pages: list[int] = []
                for pg_num in range(p_start, eff_end + 1):
                    rc_txt, out_txt, _ = await self._exec(
                        env,
                        f"pdftotext -layout -f {pg_num} -l {pg_num} {shlex.quote(p)} - 2>/dev/null || true",
                        timeout_sec=10,
                    )
                    clean_txt = (out_txt or "").strip()
                    if rc_txt == 0 and len("".join(clean_txt.split())) >= 100 and clean_txt.count("\ufffd") <= 3:
                        text_blocks.append(f"=== {p} (trang {pg_num}, pdftotext) ===\n{clean_txt}")
                    else:
                        scan_pages.append(pg_num)
                if eff_end < p_end and not scan_pages:
                    capped_note = f"\n(Đã giới hạn tới trang {eff_end} mỗi lượt — truyền `page_start={eff_end + 1}` để đọc tiếp.)"
                if not scan_pages:
                    continue
                ocr_dir = f"/tmp/vnpt_pdf_{uuid.uuid4().hex[:8]}"
                prefix = f"{ocr_dir}/p"
                rc_pdf, out_pdf, err_pdf = await self._exec(
                    env,
                    f"mkdir -p {ocr_dir} && pdftoppm -jpeg -r 140 -f {min(scan_pages)} -l {max(scan_pages)} {shlex.quote(p)} {prefix} && ls -1 {prefix}*.jpg 2>/dev/null || true",
                    timeout_sec=30,
                )
                jpgs = sorted(ln.strip() for ln in out_pdf.splitlines() if ln.strip().endswith((".jpg", ".jpeg")))
                if not jpgs:
                    errors.append(f"=== {p} ===\n(Lỗi chuyển PDF sang ảnh rc={rc_pdf}: {(err_pdf or out_pdf)[:200]})")
                    continue
                base_pg = min(scan_pages)
                scan_set = set(scan_pages)
                for idx_pg, jpg in enumerate(jpgs):
                    pg_num = base_pg + idx_pg
                    if pg_num not in scan_set:
                        continue
                    if len(items) >= max_items:
                        skipped_paths.append(f"{p}#p{pg_num}")
                        break
                    label = f"{p} (trang {pg_num})"
                    items.append((label, jpg, (f"{p}#p{pg_num}", sz, mtime, high_precision, prompt_hash)))
                if eff_end < p_end:
                    capped_note = f"\n(Đã giới hạn tối đa {max_items} ảnh/trang mỗi lượt — truyền `page_start={eff_end + 1}` để đọc tiếp.)"
            else:
                items.append((p, p, (p, sz, mtime, high_precision, prompt_hash)))
        if skipped_paths:
            preview = ", ".join(skipped_paths[:10]) + (f" (+{len(skipped_paths) - 10})" if len(skipped_paths) > 10 else "")
            capped_note += f"\n(CHƯA xử lý {len(skipped_paths)} mục: {preview} — gọi thêm `extract_vision` cho các mục này.)"

        if not items:
            if text_blocks:
                return "\n\n".join(text_blocks + errors) + capped_note, True, 0, 0
            return "\n\n".join(errors) or "Không có ảnh hợp lệ để trích xuất.", False, 0, 0

        vision_model = models["pro"] if high_precision else models["swift"]
        base_prompt = (
            "Trích xuất NGUYÊN VĂN toàn bộ chữ tiếng Việt (giữ đúng dấu, mã hiệu, ngày tháng, con số, đơn vị tiền tệ) "
            "và trình bày lại mọi bảng biểu thành bảng Markdown chuẩn. Không bịa thêm dữ liệu, đánh dấu `[mờ]` nếu không đọc rõ."
        )
        if prompt_extra:
            base_prompt += f"\nYêu cầu trọng tâm:\n{prompt_extra}"

        sem = asyncio.Semaphore(2)
        t_vis_start = time.monotonic()

        async def _ocr_one(label: str, img_path: str, ckey: tuple[str, int, int, bool, str]) -> tuple[str, int, int, bool]:
            tier_tag = "v-pro" if ckey[3] else "v-swift"
            f_key = (ckey[0], ckey[1], ckey[2])
            prev_any = ocr_file_index.get(f_key) if ocr_file_index is not None else None
            if not force_reocr and ckey in vision_cache:
                cached_txt, saved_p = vision_cache[ckey]
                preview = cached_txt[:1200] + ("\n…[đã rút gọn — xem toàn văn tại tệp bên trên]" if len(cached_txt) > 1200 else "")
                return (
                    f"=== {label} (ĐÃ OCR bằng {tier_tag}, lưu tại {saved_p} — dùng exec_python/read_file tra cứu, KHÔNG OCR lặp) ===\n{preview}",
                    0,
                    0,
                    True,
                )
            if not force_reocr and prev_any is not None and prev_any[0]:
                cached_txt, saved_p = prev_any[1], prev_any[2]
                preview = cached_txt[:1200] + ("\n…[đã rút gọn — xem toàn văn tại tệp bên trên]" if len(cached_txt) > 1200 else "")
                return (
                    f"=== {label} (ĐÃ OCR v-pro trước đó với prompt khác, lưu tại {saved_p} — KHÔNG OCR lặp; đọc tệp bằng exec_python/read_file) ===\n{preview}",
                    0,
                    0,
                    True,
                )
            if force_reocr and prev_any is not None and prev_any[0]:
                prev_txt, saved_p = prev_any[1], prev_any[2]
                prev_reocr = reocr_counts.get(f_key, 0) if reocr_counts is not None else 0
                batch_reocr_too_broad = len(paths) > 1 or remaining_sec < 240.0
                is_clean_full = len(prev_txt.strip()) >= 120 and "[mờ]" not in prev_txt.lower()
                if prev_reocr >= 1 or (is_clean_full and batch_reocr_too_broad):
                    preview = prev_txt[:1500] + ("\n…[đã rút gọn — xem toàn văn tại tệp bên trên]" if len(prev_txt) > 1500 else "")
                    if prev_reocr >= 1:
                        reason = "đã đạt giới hạn re-OCR (1 lần/ảnh)"
                    elif len(paths) > 1:
                        reason = "chỉ cho phép force_reocr=True từng ảnh đơn lẻ khi nghi sai số, không re-OCR cả lô"
                    else:
                        reason = "không đủ thời gian (<240s) để re-OCR ảnh đã có bản v-pro"
                    return (
                        f"=== {label} (CHẶN RE-OCR LẶP: {reason}; dùng bản lưu tại {saved_p}) ===\n{preview}",
                        0,
                        0,
                        True,
                    )
            async with sem:
                data_url, info = await self._read_image_data_url(env, img_path, max_dim=1800 if high_precision else 1400)
                if not data_url:
                    return f"=== {label} ===\n(Lỗi đọc ảnh: {info})", 0, 0, False
                candidates = [vision_model]
                if models.get("swift") and models["swift"] != vision_model:
                    candidates.append(models["swift"])
                last_err = ""
                for cand_m in candidates:
                    rem_left = max(5.0, remaining_sec - (time.monotonic() - t_vis_start))
                    kwargs: dict[str, Any] = {
                        "model": cand_m,
                        "messages": [
                            {
                                "role": "user",
                                "content": [
                                    {"type": "text", "text": base_prompt},
                                    {"type": "image_url", "image_url": {"url": data_url}},
                                ],
                            }
                        ],
                        "temperature": 0,
                        "stream": False,
                        "max_tokens": 3072,
                    }
                    if "pro" not in cand_m.lower():
                        kwargs["extra_body"] = {"chat_template_kwargs": {"enable_thinking": False}}
                    for att_v in range(3):
                        rem_try = max(5.0, remaining_sec - (time.monotonic() - t_vis_start))
                        try:
                            resp = await asyncio.wait_for(
                                client.chat.completions.create(**kwargs),
                                timeout=min(40.0 if "pro" in cand_m.lower() else 30.0, rem_try),
                            )
                            content = (resp.choices[0].message.content or "").strip() or "(Trống)"
                            usage = getattr(resp, "usage", None)
                            pt = int(getattr(usage, "prompt_tokens", 0) or 0)
                            ct = int(getattr(usage, "completion_tokens", 0) or 0)
                            ocr_id = hashlib.sha1(f"{ckey[0]}|{ckey[1]}|{ckey[2]}|{ckey[3]}|{ckey[4]}".encode("utf-8", "ignore")).hexdigest()[:12]
                            saved_p = f"/tmp/work/ocr/{ocr_id}.txt"
                            try:
                                await self._upload_text(env, saved_p, content)
                            except Exception:
                                saved_p = ""
                            vision_cache[ckey] = (content, saved_p or "(chưa lưu)")
                            if ocr_file_index is not None:
                                prev_e = ocr_file_index.get(f_key)
                                if prev_e is None or ckey[3] or not prev_e[0]:
                                    ocr_file_index[f_key] = (ckey[3], content, saved_p or "(chưa lưu)")
                            if force_reocr and reocr_counts is not None:
                                reocr_counts[f_key] = reocr_counts.get(f_key, 0) + 1
                            if force_reocr and read_file_cache is not None and saved_p:
                                for _rk in [k for k in read_file_cache if k and k[0] == saved_p]:
                                    read_file_cache.pop(_rk, None)
                            if ws_index is not None and saved_p:
                                ws_index.record_ocr_file(ckey[0], saved_p)
                            save_note = f" [toàn văn đã lưu tại {saved_p} — tra cứu bằng exec_python/read_file, KHÔNG OCR lặp]" if saved_p else ""
                            return f"=== {label} ({'v-pro' if 'pro' in cand_m.lower() else 'v-swift'}){save_note} ===\n{content}", pt, ct, True
                        except Exception as exc:
                            last_err = f"{type(exc).__name__}: {exc}"
                            is_rl = isinstance(exc, RateLimitError) or "429" in last_err
                            is_5xx = isinstance(exc, InternalServerError) or (
                                isinstance(exc, APIStatusError) and exc.status_code in (429, 500, 502, 503, 504)
                            )
                            if (is_rl or is_5xx) and att_v < 2 and rem_try > 15.0:
                                await asyncio.sleep(RATE_LIMIT_BACKOFF_SEC[min(att_v, 2)] + random.uniform(0.2, 0.9))
                                continue
                            break
                return f"=== {label} ===\n(Lỗi trích xuất vision: {last_err})", 0, 0, False

        results = await asyncio.gather(*(_ocr_one(lbl, ip, ck) for lbl, ip, ck in items))
        blocks = list(text_blocks) + list(errors)
        total_pt = 0
        total_ct = 0
        any_ok = False
        for blk, pt, ct, ok_i in results:
            blocks.append(blk)
            total_pt += pt
            total_ct += ct
            if ok_i:
                any_ok = True
        merged = "\n\n".join(blocks) + capped_note
        return merged, any_ok, total_pt, total_ct

    async def _collect_red_team_evidence(self, env: BaseEnvironment, out_check: str) -> tuple[str, str]:
        """Collect bounded /app/output previews and recent writes.jsonl receipts (0 LLM tokens)."""
        py = (
            "import json, os, sys\n"
            "out_parts = []\n"
            "root = '/app/output'\n"
            "if os.path.isdir(root):\n"
            "  for dp, _, fns in os.walk(root):\n"
            "    for fn in sorted(fns):\n"
            "      p = os.path.join(dp, fn)\n"
            "      if p.endswith('.xlsx') or p.endswith('.xls'):\n"
            "        try:\n"
            "          if '/tmp' not in sys.path: sys.path.append('/tmp')\n"
            "          import vnpt_kit\n"
            "          smap = vnpt_kit.read_xlsx_sheets(p)\n"
            "          for sn, sv in list(smap.items())[:3]:\n"
            "            tbl = vnpt_kit.read_table(p, sheet=sn)\n"
            "            out_parts.append(f'=== {p} [{sn}] ({len(tbl)} rows) ===\\n' + json.dumps(tbl[:25], ensure_ascii=False))\n"
            "        except Exception as e:\n"
            "          out_parts.append(f'=== {p} (err={e}) ===')\n"
            "      elif os.path.getsize(p) <= 200000:\n"
            "        try:\n"
            "          txt = open(p, 'r', encoding='utf-8-sig', errors='replace').read()\n"
            "          if len(txt) > 5500: txt = txt[:3800] + '\\n...\\n' + txt[-1500:]\n"
            "          out_parts.append(f'=== {p} ===\\n' + txt)\n"
            "        except Exception as e:\n"
            "          out_parts.append(f'=== {p} (err={e}) ===')\n"
            "mut_lines = []\n"
            "mp = '/tmp/work/writes.jsonl'\n"
            "if os.path.isfile(mp):\n"
            "  try:\n"
            "    mut_lines = open(mp, 'r', encoding='utf-8', errors='replace').read().splitlines()[-20:]\n"
            "  except Exception: pass\n"
            "print(json.dumps({'preview': '\\n\\n'.join(out_parts)[:6200], 'mutations': '\\n'.join(mut_lines)[:2500]}, ensure_ascii=False))\n"
        )
        rc, out, _ = await self._exec(env, f"python3 -c {shlex.quote(py)}", timeout_sec=10)
        preview, muts = "", ""
        if rc == 0 and out.strip():
            try:
                obj = json.loads(out.strip().splitlines()[-1])
                preview = str(obj.get("preview") or "")
                muts = str(obj.get("mutations") or "")
            except (ValueError, TypeError):
                preview = out[:4000]
        evidence = f"OUT_CHECK: {out_check}\n" + (f"MUTATIONS_LOG:\n{muts}" if muts else "MUTATIONS_LOG: (không có)")
        return preview, evidence

    async def _run_red_team_verifier(
        self,
        client: AsyncOpenAI,
        pro_model: str,
        *,
        instruction: str,
        surface_type: str,
        summary: str,
        output_preview: str,
        evidence: str,
        pinned_facts: str,
        remaining_sec: float,
    ) -> tuple[bool, str, int, int]:
        """Run stateless zero-history v-pro verifier (response_format=json_object). Fails open on error."""
        v_msgs = build_verifier_messages(
            instruction=instruction,
            surface_type=surface_type,
            summary=summary,
            output_preview=output_preview,
            evidence=evidence,
            pinned_facts=pinned_facts,
        )
        kwargs: dict[str, Any] = {
            "model": pro_model,
            "messages": v_msgs,
            "temperature": 0,
            "stream": False,
            "max_tokens": 4096,
            "response_format": {"type": "json_object"},
        }
        if "pro" in pro_model.lower():
            kwargs["reasoning_effort"] = "low"
        try:
            resp = await asyncio.wait_for(
                client.chat.completions.create(**kwargs),
                timeout=min(40.0, max(10.0, remaining_sec - 55.0)),
            )
            msg_rt = resp.choices[0].message
            content = (msg_rt.content or "").strip()
            usage = getattr(resp, "usage", None)
            pt = int(getattr(usage, "prompt_tokens", 0) or 0)
            ct = int(getattr(usage, "completion_tokens", 0) or 0)
            should_bounce, note, _ = parse_verifier_verdict(content)
            if not content:
                fr = getattr(resp.choices[0], "finish_reason", None)
                note = f"Red-team trả content rỗng (finish_reason={fr}) — fail-open."
            elif "Không parse được" in note:
                note = f"{note} raw={content[:140]!r}"
            return should_bounce, note, pt, ct
        except Exception as exc:
            return False, f"Red-team bỏ qua (fail-open: {type(exc).__name__})", 0, 0

    async def _check_finish(
        self,
        env: BaseEnvironment,
        initial_hashes: dict[str, str],
        expected_outputs: list[str],
        bg_jobs: dict[str, dict[str, Any]],
        *,
        summary: str,
        finalize_mode: bool,
        active_model: str,
        pro_model: str,
        step_idx: int,
        remaining_sec: float,
        finish_audit_bounces: int,
        client: AsyncOpenAI | None = None,
        instruction: str = "",
        surface_type: str = "pure_cli",
        pinned_facts: str = "",
        has_mutations: bool = False,
        task_tokens: int = 0,
        soft_out_rejects: int = 0,
        last_mutation_step: int = 0,
        last_answer_write_step: int = 0,
        stale_answer_warned_for_mut: int = 0,
    ) -> tuple[bool, str, bool, int]:
        """Always validate hashes, outputs, and running bg_jobs on EVERY finish attempt; run 1 red-team or v-pro bounce.

        Returns: (accepted, tool_text, should_bounce_pro, new_finish_audit_bounces)
        """
        self._last_soft_out_rejects = soft_out_rejects
        self._last_stale_answer_warned_for_mut = stale_answer_warned_for_mut
        still_running = [f"{j['id']}({j['label'] or 'job'})" for j in bg_jobs.values() if j["status"] == "running"]
        now_hashes = await self._snapshot_hashes(env)
        changed = [k for k, v in initial_hashes.items() if now_hashes.get(k) != v]
        out_check = await self._validate_outputs(env, expected_outputs=expected_outputs)
        hard_issues, soft_issues = _classify_output_issues(out_check)
        if (still_running and not finalize_mode) or changed or hard_issues:
            tool_text = (
                "CẢNH BÁO TỰ KIỂM TRA TRƯỚC KHI FINISH:\n"
                f"- Tác vụ nền còn chạy: {', '.join(still_running) if still_running else 'không'}\n"
                f"- Tệp gốc bị đổi/xóa: {changed[:10] if changed else 'không'}\n"
                f"- Kiểm tra `/app/output`: {out_check}\n"
                "Hãy chờ/dừng tác vụ nền hoặc khắc phục lỗi trước khi gọi `finish` lần nữa."
            )
            return False, tool_text, False, finish_audit_bounces
        if soft_issues and soft_out_rejects < 1:
            self._last_soft_out_rejects = soft_out_rejects + 1
            tool_text = (
                "CẢNH BÁO MỀM TRƯỚC KHI FINISH (từ chối 1 lần duy nhất):\n"
                f"- Kiểm tra `/app/output`: {out_check}\n"
                "Hãy kiểm tra lại phân trang/nguồn dữ liệu xem kết quả có thực sự rỗng (hoặc dư dòng trống cuối CSV) không. "
                "Nếu ĐÚNG là rỗng sau khi kiểm chứng, gọi `finish` lại lần nữa để xác nhận chốt."
            )
            return False, tool_text, False, finish_audit_bounces
        soft_confirmed_note = " (đã xác nhận kết quả rỗng)" if soft_issues else ""
        if (
            not finalize_mode
            and remaining_sec > 30.0
            and last_mutation_step > last_answer_write_step > 0
            and "answer.json" in (out_check or "").lower()
            and stale_answer_warned_for_mut != last_mutation_step
        ):
            self._last_stale_answer_warned_for_mut = last_mutation_step
            tool_text = (
                f"CẢNH BÁO: Bạn vừa thực hiện thao tác ghi/duyệt/từ chối dữ liệu (bước {last_mutation_step}) "
                f"SAU lần ghi answer.json gần nhất (bước {last_answer_write_step}). "
                "Hãy đọc lại trạng thái DB/API và cập nhật answer.json nếu cần trước khi gọi finish."
            )
            return False, tool_text, False, finish_audit_bounces
        has_out_or_mut = bool("FILES:" in out_check or has_mutations)
        if client is not None and should_run_red_team(
            finish_audit_bounces=finish_audit_bounces,
            remaining_sec=remaining_sec,
            task_tokens=task_tokens,
            step_idx=step_idx,
            max_steps=MAX_STEPS,
            finalize_mode=finalize_mode,
            has_output_or_mutation=has_out_or_mut,
        ):
            out_preview, rt_evidence = await self._collect_red_team_evidence(env, out_check)
            bounce, rt_note, rt_pt, rt_ct = await self._run_red_team_verifier(
                client,
                pro_model,
                instruction=instruction,
                surface_type=surface_type,
                summary=summary,
                output_preview=out_preview,
                evidence=rt_evidence,
                pinned_facts=pinned_facts,
                remaining_sec=remaining_sec,
            )
            self._last_rt_tokens = (rt_pt, rt_ct)
            self._last_rt_note = rt_note
            if bounce:
                tool_text = f"KIỂM TRA ĐỐI KHÁNG (RED-TEAM) PHÁT HIỆN LỖI CẦN SỬA:\n{rt_note}"
                return False, tool_text, True, finish_audit_bounces + 1
            tool_text = f"Tự kiểm tra ĐẠT (dữ liệu gốc nguyên vẹn; red-team: {rt_note}){soft_confirmed_note}. {out_check}. Kết thúc: {summary}"
            return True, tool_text, False, finish_audit_bounces + 1
        if active_model != pro_model and finish_audit_bounces < 1 and step_idx <= MAX_STEPS - 4 and remaining_sec >= 60.0:
            tool_text = (
                f"Kiểm tra tệp ĐẠT ({out_check}). Chuyển sang `v-pro` rà soát lần cuối "
                "(phân trang total, quy chế/ngoại lệ, read-back) trước khi chốt."
            )
            return False, tool_text, True, finish_audit_bounces + 1
        tool_text = f"Tự kiểm tra ĐẠT (dữ liệu gốc nguyên vẹn){soft_confirmed_note}. {out_check}. Kết thúc: {summary}"
        return True, tool_text, False, finish_audit_bounces

    async def run(self, instruction: str, environment: BaseEnvironment, context: AgentContext) -> None:
        base_url = self.model_connection.resolved_base_url
        api_key = self.model_connection.api_key
        models = _pick_models(os.environ.get("VNPTAI_MODELS"), self.model_connection.model_id)
        route_mode = os.environ.get("VNPT_ROUTE_MODE", "balanced").strip().lower()

        client = AsyncOpenAI(base_url=base_url, api_key=api_key, timeout=120.0, max_retries=1)
        traj = TrajectoryWriter(self.logs_dir, self.name(), self.version(), models["pro" if route_mode == "pro" else "swift"])
        transcript_buf: list[str] = []

        t0 = time.monotonic()
        initial_hashes = await self._snapshot_hashes(environment)
        await self._upload_text(environment, "/tmp/vnpt_kit.py", VNPT_KIT_PY)
        _, probe_raw, _ = await self._exec(
            environment,
            ENV_PROBE_CMD,
            timeout_sec=15,
        )
        ls_out, env_intro, env_hint = _format_env_probe(probe_raw)
        dossier = extract_probe_dossier(probe_raw)
        probe_files = dossier["files"]
        surf_probed, has_gui_api, has_x11 = dossier["probed"], dossier["has_gui_api"], dossier["has_x11"]
        x11_display = dossier["x11_display"] or ":99"
        probe_hosts = dossier["hosts"]
        file_schema = dossier["schema"]
        probe_imgs = extract_probe_images(probe_raw)
        api_map = ""
        blocked_http_hosts: list[str] = []
        non_gui_hosts = [h for h in probe_hosts if h.endswith(".local") and "gui" not in h.lower()]
        if non_gui_hosts:
            api_map = await self._probe_web_apis(environment, probe_hosts)
        is_pure_gui = surf_probed and (has_gui_api or has_x11) and not api_map
        _parallel_tools = {"run_parallel", "start_job", "check_jobs", "kill_job"}
        active_tools = [
            t for t in TOOL_SCHEMAS
            if not (surf_probed and not has_gui_api and t.get("function", {}).get("name") == "gui_desktop")
            and not (surf_probed and not has_x11 and t.get("function", {}).get("name") == "x11_gui")
            and not (is_pure_gui and t.get("function", {}).get("name") in _parallel_tools)
        ]
        if has_gui_api and non_gui_hosts and not api_map:
            probe_py = (
                "import json, socket\n"
                f"hosts = json.loads({json.dumps(non_gui_hosts[:4])!r})\n"
                "blocked = []\n"
                "for h in hosts:\n"
                "  ok = False\n"
                "  for port in (80, 8080, 8000, 3000, 5000):\n"
                "    try:\n"
                "      s = socket.create_connection((h, port), timeout=1.0)\n"
                "      s.close(); ok = True; break\n"
                "    except OSError: pass\n"
                "  if not ok: blocked.append(h)\n"
                "print(json.dumps(blocked))\n"
            )
            rc_bh, out_bh, _ = await self._exec(environment, f"python3 -c {shlex.quote(probe_py)}", timeout_sec=10)
            if rc_bh == 0 and out_bh.strip():
                try:
                    parsed_bh = json.loads(out_bh.strip().splitlines()[-1])
                    if isinstance(parsed_bh, list):
                        blocked_http_hosts = [str(x) for x in parsed_bh if x]
                except ValueError:
                    pass
        expected_outputs = _extract_expected_outputs(instruction)

        gui_api_hint = ""
        if has_gui_api:
            if blocked_http_hosts:
                gui_api_hint = (
                    f"### CẢNH BÁO GUI API (đã xác minh đầu bài):\n"
                    f"HTTP/TCP trực tiếp tới `{', '.join(blocked_http_hosts)}` BỊ CHẶN từ CLI — "
                    f"**CẤM** mất bước thử `curl`/`urllib`/`HttpSession` tới các host này. Hãy mở `gui_desktop` ngay từ bước 1!\n"
                )
            elif not api_map:
                gui_api_hint = (
                    "### CẢNH BÁO GUI API (mạng backend cô lập):\n"
                    "Container này chỉ giao tiếp với ứng dụng qua `gui_desktop` (`/app/.gui_token`). "
                    "Mọi URL hiển thị trên thanh địa chỉ trình duyệt (như `erp.local`, `*.local`, `localhost:8080`, `127.0.0.1:8080`) "
                    "**KHÔNG** truy cập được từ CLI/Python — **CẤM** dò `socket`/`urllib`/`curl`/`/etc/hosts`/`ip route` hay tìm mã nguồn app. "
                    "Hãy thao tác 100% qua `gui_desktop` ngay từ bước 1 (và gom nhiều bước chắc chắn vào `actions=[...]`).\n"
                )

        gui_policy_hint = ""
        if has_gui_api or has_x11:
            policy_docs = [
                pf for pf in probe_files
                if pf.lower().endswith((".pdf", ".docx"))
                or (
                    pf.lower().endswith((".txt", ".md"))
                    and any(kw in pf.lower() for kw in POLICY_KEYWORDS)
                )
            ]
            if policy_docs:
                doc_list = ", ".join(policy_docs[:6]) + (f" (+{len(policy_docs) - 6})" if len(policy_docs) > 6 else "")
                gui_policy_hint = (
                    f"### QUY TẮC BẮT BUỘC TRƯỚC KHI BẤM GUI:\n"
                    f"Phát hiện tài liệu quy chế/hướng dẫn trên máy: `{doc_list}`. "
                    f"Hãy gọi `read_file` đọc đầy đủ tài liệu này và gọi `pin_fact(key='policy', ...)` NGAY Ở BƯỚC 1–2 "
                    f"trước khi duyệt/từ chối/chỉnh sửa trên GUI — **KHÔNG** suy đoán quy chế từ ảnh chụp màn hình nhỏ.\n"
                )

        gui_state_hint = ""
        if has_gui_api or has_x11:
            schema_note = (
                " Schema `gui_desktop`: gọi đơn lẻ dùng tham số cấp trên `\"action\"`, trong mảng `actions` bắt buộc dùng `\"type\"`."
                if has_gui_api else ""
            )
            gui_state_hint = (
                "### Lập kế hoạch & ghi nhớ trạng thái GUI:\n"
                "Trước khi duyệt/từ chối/chỉnh sửa hàng loạt, ghim quy chế vào `key='policy'` (không đọc lại PDF đã ghim) rồi gọi `pin_fact(key='plan', ...)` liệt kê từng mục `[ ]`/`[x]` và cập nhật sau mỗi mục (lưu số liệu màn hình vào `key='gui_state'`). "
                "Theo dõi `[MÀN HÌNH: S#->S#]` và `diff%` — KHÔNG bấm lặp tọa độ/phím báo `(KHÔNG đổi)`, `(đổi nhỏ)` hay `(LẶP S#)`."
                + schema_note + "\n"
            )

        skill_keys = select_skills(
            dossier={**dossier, "images": probe_imgs},
            instruction=instruction,
            api_map=api_map,
        )
        skill_block = render_skill_block(skill_keys)

        vision_hint = ""
        if len(probe_imgs) >= 2 or "SCANNED" in file_schema:
            img_preview = ", ".join(probe_imgs[:6]) + (f" (+{len(probe_imgs) - 6})" if len(probe_imgs) > 6 else "")
            vision_hint = (
                f"### Gợi ý OCR song song:\nPhát hiện {len(probe_imgs)} ảnh"
                + (f" ({img_preview})" if img_preview else "")
                + (" và PDF scan" if "SCANNED" in file_schema else "")
                + " — gọi `extract_vision(paths=[...])` 1 lượt song song (mặc định `high_precision=True`, lưu toàn văn tại `/tmp/work/ocr/*.txt`).\n"
            )

        user_intro = (
            f"### Nhiệm vụ:\n{instruction}\n\n"
            f"### Trạng thái ban đầu `/app`:\n```\n{_truncate(ls_out, 2500)}\n```\n"
            + (f"### Khả năng container:\n{env_intro}\n" if env_intro else "")
            + (f"### Cấu trúc tệp dữ liệu:\n{file_schema}\n" if file_schema else "")
            + (f"### Kỹ năng phù hợp:\n{skill_block}\n" if skill_block else "")
            + gui_api_hint
            + gui_policy_hint
            + gui_state_hint
            + vision_hint
            + (f"### Bản đồ Web/API (tự dò đầu bài — dùng `vnpt_kit.HttpSession` + `get_all_pages`):\n```\n{api_map}\n```\n" if api_map else "")
            + "Đã cài sẵn `/tmp/vnpt_kit.py`. Ưu tiên `exec_python` cho khám phá/xử lý/ghi kết quả, `extract_vision` cho nhiều ảnh/PDF scan, `read_file` cho từng tệp cụ thể và `pin_fact` để ghim quy chế."
        )
        task_sys_prompt = build_system_prompt(
            has_gui_api=bool(has_gui_api) if surf_probed else True,
            has_x11=bool(has_x11) if surf_probed else True,
            has_parallel=not is_pure_gui,
        )
        messages: list[dict[str, Any]] = [
            {"role": "system", "content": task_sys_prompt},
            {"role": "user", "content": user_intro},
        ]
        pinned_indices: set[int] = set()
        immutable_indices: set[int] = set()
        noise_indices: set[int] = set()
        pinned_facts: list[str] = []
        pinned_key_to_idx: dict[str, int] = {}
        ws_index = WorkspaceIndex(env_hint=env_hint, app_files=probe_files)
        for _bh in blocked_http_hosts:
            ws_index.record_blocked_host(_bh)
        traj.add_step(source="user", message=instruction)

        cmd_counter = 0
        job_counter = 0
        bg_jobs: dict[str, dict[str, Any]] = {}
        consecutive_errors = 0
        consecutive_llm_timeouts = 0
        recent_sigs: list[str] = []
        recent_err_outs: list[str] = []
        ok_cmd_steps: dict[str, int] = {}
        last_gui_sig: str | None = None
        last_gui_img_sig: str | None = None
        last_gui_thumb: bytes | None = None
        last_gui_frame: tuple[int, int, bytes] | None = None
        last_gui_diff_pct: float | None = None
        gui_thumb_history: list[bytes] = []
        last_x11_struct: dict[str, str] | None = None
        gui_trace_dir = _resolve_gui_trace_dir(self.logs_dir)
        micro_diff_streak = 0
        visual_detail_task = needs_visual_detail(instruction)
        screen_id_map: dict[str, str] = {}
        seen_gui_transitions: set[tuple[str, str, str]] = set()
        gui_loop_epochs: dict[tuple[str, str, str], int] = {}
        progress_epoch = 0
        last_progress_step = 0
        policy_pinned = False
        plan_pinned = False
        pdf_screen_sids: set[str] = set()
        last_pdf_remind_step = -10
        inst_low = (instruction or "").lower()
        is_batch_gui_task = bool(
            (has_gui_api or has_x11)
            and any(
                k in inst_low
                for k in (
                    "duyệt", "phê duyệt", "hàng loạt", "tất cả", "danh sách", "phiếu",
                    "nhiều", "cập nhật", "đối chiếu", "d2.", "bảng lương", "chấm công",
                )
            )
        )
        finalize_reserve_sec = GUI_FINALIZE_RESERVE_SEC if is_batch_gui_task else FINALIZE_RESERVE_SEC
        last_gui_simple_exec = False
        gui_mutated_since_verify = False
        gui_verify_epoch = 0
        gui_verify_blocked_epoch = -1
        gui_verify_blocked_once = False
        gui_action_mutates = 0
        gui_submit_like_count = 0
        last_gui_mutation_step = 0
        last_answer_write_step = 0
        stale_answer_warned_for_mut = 0
        self._last_stale_answer_warned_for_mut = 0
        unproductive_hint_sent = False
        soft_out_rejects = 0
        self._last_soft_out_rejects = 0
        last_type_step = -10
        last_type_submitted = False
        gui_in_error_or_loop = False
        reload_warned_for_type = -10
        prev_gui_had_clear_or_find = False
        solo_non_gui_streak = 0
        single_gui_click_streak = 0
        only_scroll_streak = 0
        finish_plan_warned = False
        recent_gui_img_sigs: list[str] = []
        recent_gui_states: list[tuple[str, str, tuple[int, int] | None]] = []
        consec_single_scroll = 0
        single_bash_streak = 0
        single_gui_streak = 0
        plan_nudge_sent = False
        last_gui_nav_only = False
        gui_stuck_count = 0
        unchanged_img_count = 0
        last_click_xy: tuple[int, int] | None = None
        last_gui_click_xy: tuple[int, int] | None = None
        escalate_next = False
        saw_image_next = False
        force_medium_next = False
        pro_cooldown = 0
        finish_audit_bounces = 0
        last_turn_image_msgs = 0
        mutations_line_count = 0
        step_warn_sent = False
        finalize_mode_sent = False
        token_warn_sent = False
        self._last_rt_tokens = (0, 0)
        self._last_rt_note = ""
        failed_pdf_paths: set[str] = set()
        global_pdf_tripped = False
        completed_mutation_fps: set[str] = set()
        uncertain_mutation_fps: set[str] = set()
        summary_cache: dict[tuple[str, int, str, str], str] = {}
        vision_cache: dict[tuple[str, int, int, bool, str], tuple[str, str]] = {}
        ocr_file_index: dict[tuple[str, int, int], tuple[bool, str, str]] = {}
        reocr_counts: dict[tuple[str, int, int], int] = {}
        view_image_counts: dict[str, int] = {}
        read_file_cache: dict[tuple[Any, ...], tuple[int, str, bool]] = {}
        read_file_counts: dict[str, int] = {}
        last_tool_name: str | None = None
        last_tool_args: dict[str, Any] | None = None
        total_in = 0
        total_out = 0

        def _coarse_gui_action_sig(g_args: dict[str, Any]) -> str:
            def _norm_coarse(item: dict[str, Any]) -> dict[str, Any]:
                d: dict[str, Any] = {}
                act_v = str(item.get("type") or item.get("action") or "screenshot").strip().lower()
                d["t"] = act_v
                if item.get("x") is not None and item.get("y") is not None:
                    d["x"] = (_coord_int(item.get("x"), 0) // 24) * 24
                    d["y"] = (_coord_int(item.get("y"), 0) // 24) * 24
                if isinstance(item.get("text"), str):
                    d["tl"] = len(item["text"])
                if item.get("keys") or item.get("key"):
                    d["k"] = item.get("keys") or item.get("key")
                if item.get("dy") is not None:
                    d["dy"] = _coord_int(item.get("dy"), 0)
                return d

            raw_acts = g_args.get("actions")
            if isinstance(raw_acts, list) and raw_acts:
                norm_acts = [_norm_coarse(a) for a in raw_acts if isinstance(a, dict)]
                if len(norm_acts) == 1:
                    raw_str = json.dumps(norm_acts[0], sort_keys=True, ensure_ascii=False)
                else:
                    raw_str = json.dumps(norm_acts, sort_keys=True, ensure_ascii=False)
            else:
                raw_str = json.dumps(_norm_coarse(g_args), sort_keys=True, ensure_ascii=False)
            return hashlib.sha1(raw_str.encode("utf-8", "ignore")).hexdigest()[:12]

        def _note_gui_screen(
            tool_name: str,
            s_idx: int,
            g_args: dict[str, Any],
            img_sig: str,
            prev_img_sig: str | None,
            is_action: bool,
        ) -> tuple[str, str, bool]:
            nonlocal last_pdf_remind_step
            existed_before = img_sig in screen_id_map
            cur_sid = screen_id_map.setdefault(img_sig, f"S{len(screen_id_map)}")
            if prev_img_sig is None:
                state_pair = cur_sid
                status_txt = "màn đầu"
                is_noop = False
            else:
                prev_sid = screen_id_map.setdefault(prev_img_sig, f"S{len(screen_id_map)}")
                state_pair = f"{prev_sid}->{cur_sid}"
                coarse_sig = _coarse_gui_action_sig(g_args)
                trans_key = (prev_sid, coarse_sig, cur_sid)
                prev_epoch = gui_loop_epochs.get(trans_key)
                repeated_without_progress = prev_epoch is not None and prev_epoch == progress_epoch
                if is_action:
                    seen_gui_transitions.add(trans_key)
                    gui_loop_epochs[trans_key] = progress_epoch
                if is_action and img_sig == prev_img_sig:
                    status_txt = "KHÔNG đổi"
                    is_noop = True
                elif is_action and existed_before and repeated_without_progress:
                    status_txt = f"unproductive_loop {cur_sid}!"
                    is_noop = True
                elif is_action and existed_before:
                    status_txt = f"quay lại {cur_sid}"
                    is_noop = False
                elif not is_action:
                    status_txt = "chụp màn"
                    is_noop = False
                else:
                    status_txt = "đổi"
                    is_noop = False
            entry = ws_index.record_gui_click(
                s_idx,
                g_args,
                outcome=f"{state_pair} ({status_txt})",
                is_noop_or_loop=is_noop,
                state_pair=state_pair,
            )
            if entry:
                tail_desc = entry.split(":", 1)[-1]
                ws_index.record_action(s_idx, f"{tool_name} {tail_desc}")
            return state_pair, status_txt, is_noop

        try:
            for step_idx in range(1, MAX_STEPS + 1):
                elapsed = time.monotonic() - t0
                if elapsed > TASK_SOFT_BUDGET_SEC:
                    traj.add_step(source="system", message="Đạt ngưỡng thời gian mềm (540s), dừng an toàn.")
                    break

                rem_sec_now = TASK_SOFT_BUDGET_SEC - elapsed
                finalize_mode = elapsed >= finalize_reserve_sec or step_idx >= FINALIZE_STEP_AT
                if not token_warn_sent and (total_in + total_out) >= 450_000:
                    token_warn_sent = True
                    finalize_mode = True
                    messages.append({
                        "role": "user",
                        "content": (
                            f"[CẢNH BÁO NGÂN SÁCH TOKEN — {(total_in + total_out):,} token] "
                            "Chốt kết quả đã xác minh vào `/app/output/` (hoặc kiểm tra nhẹ read-back) và gọi `finish` ngay."
                        ),
                    })
                if finalize_mode and not finalize_mode_sent:
                    finalize_mode_sent = True
                    messages.append({
                        "role": "user",
                        "content": (
                            f"[VÙNG CHỐT KẾT QUẢ — {int(elapsed)}s/{TASK_SOFT_BUDGET_SEC}s, bước {step_idx}/{MAX_STEPS}] "
                            "Dừng đọc phân trang hoặc khám phá mới. Chạy script ghi kết quả đã xác minh (không tự bịa tệp rỗng `[]`/`{}`), kiểm tra nhẹ (<=10s) rồi gọi `finish` ngay."
                        ),
                    })

                finished_events = await self._poll_bg_jobs(environment, bg_jobs)
                for ev in finished_events:
                    ev.setdefault("done_step", step_idx)

                if step_idx in CHECKPOINT_STEPS:
                    if ws_index.gui_clicks:
                        cp_prompt = _checkpoint_prompt(step_idx, is_gui=True, has_mutations=bool(ws_index.mutations))
                        if cp_prompt:
                            messages.append({"role": "user", "content": cp_prompt})
                    elif not ws_index.mutations:
                        out_check = await self._validate_outputs(environment)
                        cp_prompt = _checkpoint_prompt(step_idx, is_gui=False, out_check=out_check, has_mutations=False)
                        if cp_prompt:
                            messages.append({"role": "user", "content": cp_prompt})
                            escalate_next = True
                            pro_cooldown = 1

                if not step_warn_sent and step_idx == STEP_WARN_AT:
                    step_warn_sent = True
                    messages.append({
                        "role": "user",
                        "content": f"Lưu ý: còn {MAX_STEPS - step_idx} bước. Hãy ưu tiên ghi kết quả vào `/app/output/`, kiểm tra ngắn gọn và gọi `finish`.",
                    })

                if _estimate_chars(messages) > MAX_HISTORY_CHARS or len(messages) > 40:
                    _compact_messages(
                        messages,
                        aggressive=False,
                        pinned_indices=pinned_indices,
                        immutable_indices=immutable_indices,
                        noise_indices=noise_indices,
                        keep_images=1,
                        protect_last_image_msgs=last_turn_image_msgs,
                    )
                    if _estimate_chars(messages) > MAX_HISTORY_CHARS:
                        _compact_messages(
                            messages,
                            aggressive=True,
                            pinned_indices=pinned_indices,
                            immutable_indices=immutable_indices,
                            noise_indices=noise_indices,
                            keep_images=1,
                            protect_last_image_msgs=last_turn_image_msgs,
                        )
                else:
                    # Keep prefix append-only while under budget, only pruning stale old image payloads.
                    img_keep = max(1, last_turn_image_msgs)
                    img_idxs = [
                        i for i, m in enumerate(messages)
                        if m.get("role") == "user"
                        and isinstance(m.get("content"), list)
                        and any(pt.get("type") == "image_url" for pt in m["content"])
                    ]
                    if len(img_idxs) > img_keep:
                        for i in img_idxs[:-img_keep]:
                            messages[i]["content"] = [
                                {"type": "text", "text": "[ảnh cũ đã rút gọn để tiết kiệm ngữ cảnh]"}
                                if pt.get("type") == "image_url"
                                else pt
                                for pt in messages[i]["content"]
                            ]

                gui_nav_fast = bool(
                    not GUI_PREFER_PRO
                    and last_tool_name in ("gui_desktop", "x11_gui")
                    and (last_gui_nav_only or last_gui_simple_exec)
                    and step_idx > 2
                    and (not is_batch_gui_task or plan_pinned)
                    and gui_stuck_count == 0
                    and unchanged_img_count == 0
                    and micro_diff_streak < 2
                    and not finalize_mode
                    and not force_medium_next
                    and not escalate_next
                    and (
                        not visual_detail_task
                        or (last_gui_diff_pct is not None and last_gui_diff_pct < 8.0)
                    )
                )
                active_model, use_pro_effort, force_tool = _select_route_v3(
                    models,
                    route_mode=route_mode,
                    step_idx=step_idx,
                    instruction=instruction,
                    escalate_next=escalate_next or pro_cooldown > 0,
                    consecutive_errors=consecutive_errors,
                    saw_image_next=saw_image_next,
                    last_tool_name=last_tool_name,
                    last_tool_args=last_tool_args,
                    gui_nav_fast=gui_nav_fast,
                )
                last_gui_nav_only = False
                last_gui_simple_exec = False
                step_effort = "medium" if (
                    rem_sec_now >= 220.0
                    and (
                        escalate_next
                        or consecutive_errors >= 2
                        or force_medium_next
                    )
                ) else "low"
                escalate_next = False
                saw_image_next = False
                force_medium_next = False
                if pro_cooldown > 0:
                    pro_cooldown -= 1

                # Persist newly completed background job notifications in messages so they are never lost.
                job_note = format_job_notifications(finished_events)
                if job_note:
                    if messages and messages[-1].get("role") == "user" and isinstance(messages[-1].get("content"), str):
                        messages[-1]["content"] = f"{messages[-1]['content']}\n\n{job_note}"
                    else:
                        messages.append({"role": "user", "content": job_note})
                transient_parts: list[str] = []
                running_labels = [
                    f"{j['id']}({j['label'] or 'job'}, {time.monotonic() - j['started_at']:.0f}s, log={j['out_path']})"
                    for j in bg_jobs.values()
                    if j["status"] == "running"
                ]
                if running_labels:
                    transient_parts.append("- Tác vụ nền đang chạy: " + "; ".join(running_labels))
                recent_done_labels = [
                    f"{j['id']}({j['label'] or 'job'}, rc={j.get('rc')}, log={j['out_path']})"
                    for j in bg_jobs.values()
                    if j["status"] == "done" and (step_idx - j.get("done_step", step_idx)) <= 4
                ]
                if recent_done_labels:
                    transient_parts.append("- Tác vụ nền vừa xong (đọc đủ bằng read_file nếu cần): " + "; ".join(recent_done_labels))
                idx_block = ws_index.render()
                if idx_block:
                    transient_parts.append(idx_block)
                if ws_index.ledger and len(messages) > 6:
                    tail_ledger = "\n".join(f"- {ln}" for ln in ws_index.ledger[-14:])[:1300]
                    transient_parts.append(f"[Tóm tắt đã làm => kết quả gần nhất]:\n{tail_ledger}")
                if step_idx >= 4 and "plan" not in ws_index.pin_keys and not plan_nudge_sent and not finalize_mode:
                    plan_nudge_sent = True
                    transient_parts.append(
                        "[GỢI Ý LẬP KẾ HOẠCH]: Chưa có `key='plan'`. Trong lượt này hãy gọi "
                        "`pin_fact(key='plan', fact='1) [ ] ... 2) [ ] ...')` liệt kê rõ mục tiêu + cách làm nhanh nhất "
                        "(gom `actions=[...]` trên GUI / 1 script `exec_python` trên CLI/API) kèm thao tác tiếp theo."
                    )
                if single_bash_streak >= 4 and (single_bash_streak - 4) % 3 == 0 and not finalize_mode:
                    transient_parts.append(
                        f"[TRÁNH DÒ LẺ]: Đã gọi lẻ `run_bash` {single_bash_streak} bước liên tiếp. "
                        "Hãy gộp toàn bộ bước dò/xử lý còn lại vào 1 script `exec_python` hoặc `run_parallel`."
                    )
                if single_gui_streak >= 5 and (single_gui_streak - 5) % 4 == 0 and not finalize_mode:
                    transient_parts.append(
                        f"[TRÁNH CLICK ĐƠN LẺ]: Đã bấm GUI đơn lẻ {single_gui_streak} bước liên tiếp. "
                        "Hãy cập nhật `key='plan'` (`[x]`/`[ ]`), gom chuỗi chắc chắn vào `actions=[...]`, "
                        "hoặc dùng phím tắt (`Ctrl+F` tìm mã rồi `Enter`/`Tab`, `PageDown`/`Home`) thay vì mò tọa độ."
                    )
                view_messages = _build_windowed_messages(
                    messages,
                    immutable_indices=immutable_indices,
                    pinned_indices=pinned_indices,
                    ledger=ws_index.ledger,
                )
                send_messages = _attach_index_block(view_messages, "\n\n".join(transient_parts))

                step_tools = active_tools
                if finalize_mode and step_idx > 10:
                    _fin_drop = {"extract_vision", "view_image", "start_job", "run_parallel"}
                    if rem_sec_now < 35.0:
                        _fin_drop |= {"gui_desktop", "x11_gui"}
                    _kept = [t for t in active_tools if t.get("function", {}).get("name") not in _fin_drop]
                    if _kept:
                        step_tools = _kept

                rem_llm = max(12.0, TASK_SOFT_BUDGET_SEC - (time.monotonic() - t0))
                llm_cap = _compute_llm_cap(active_model, elapsed, soft_budget=TASK_SOFT_BUDGET_SEC)
                is_gui_surface = bool(has_gui_api or has_x11)
                if send_messages and send_messages[-1].get("role") == "user":
                    budget_ln = _format_budget_line(step_idx, elapsed, is_gui=is_gui_surface, soft_budget=TASK_SOFT_BUDGET_SEC)
                    pacing_ln = ""
                    if is_gui_surface:
                        if solo_non_gui_streak >= 2:
                            pacing_ln = "\n(Nhịp: đã gọi tool phụ lẻ 2 lượt liên tiếp — hãy ghép `pin_fact`/`answer.json`/`read_file` song song với `gui_desktop`/`x11_gui`.)"
                            solo_non_gui_streak = 0
                        elif single_gui_click_streak >= 2:
                            pacing_ln = "\n(Nhịp: đã bấm GUI lẻ 2 lượt liên tiếp — hãy gộp chuỗi chắc chắn vào `actions=[...]` để giảm bước.)"
                            single_gui_click_streak = 0
                        elif only_scroll_streak >= 2:
                            pacing_ln = "\n(Nhịp: đã cuộn lẻ 2 lượt liên tiếp — dùng `scroll_stitch` (1 lượt ghép nhiều khung, đọc rõ chữ) hoặc `Ctrl+F` để tìm nhanh!)"
                            only_scroll_streak = 0
                    tail_txt = budget_ln + pacing_ln
                    last_u = dict(send_messages[-1])
                    if isinstance(last_u.get("content"), list):
                        last_u["content"] = [*last_u["content"], {"type": "text", "text": tail_txt}]
                    else:
                        last_u["content"] = f"{last_u.get('content') or ''}\n\n{tail_txt}".strip()
                    send_messages = [*send_messages[:-1], last_u]
                orig_model = active_model
                fallback_from: str | None = None
                try:
                    resp = await asyncio.wait_for(
                        self._call_llm_v4(
                            client,
                            active_model,
                            send_messages,
                            tools=step_tools,
                            use_pro_effort=use_pro_effort,
                            reasoning_effort=step_effort,
                            force_tool=force_tool,
                            pinned_indices=pinned_indices,
                        ),
                        timeout=llm_cap,
                    )
                except asyncio.TimeoutError:
                    resp = None
                    elapsed_after = time.monotonic() - t0
                    rem_after = TASK_SOFT_BUDGET_SEC - elapsed_after
                    if rem_after >= 18.0:
                        fb_order = (("flash", 20.0),) if rem_after < 40.0 else (("swift", 30.0), ("flash", 25.0))
                        for fb_key, fb_cap in fb_order:
                            fb_model = models.get(fb_key)
                            elapsed_fb = time.monotonic() - t0
                            rem_fb = TASK_SOFT_BUDGET_SEC - elapsed_fb
                            if not fb_model or fb_model == active_model or rem_fb < 18.0:
                                continue
                            active_model = fb_model
                            fb_timeout = (
                                min(fb_cap, max(12.0, (TASK_SOFT_BUDGET_SEC - 10.0) - elapsed_fb))
                                if elapsed_fb >= 400.0
                                else min(fb_cap, max(8.0, rem_fb - 3.0))
                            )
                            try:
                                resp = await asyncio.wait_for(
                                    self._call_llm_v4(
                                        client,
                                        active_model,
                                        send_messages,
                                        tools=step_tools,
                                        use_pro_effort=False,
                                        reasoning_effort="low",
                                        force_tool=force_tool,
                                        pinned_indices=pinned_indices,
                                    ),
                                    timeout=fb_timeout,
                                )
                                fallback_from = orig_model
                                break
                            except asyncio.TimeoutError:
                                continue
                    if resp is None:
                        consecutive_llm_timeouts += 1
                        rem_retry = TASK_SOFT_BUDGET_SEC - (time.monotonic() - t0)
                        if rem_retry >= 100.0 and consecutive_llm_timeouts < 2:
                            traj.add_step(
                                source="system",
                                message=f"LLM timeout ({int(llm_cap)}s + swift/flash fallback) ở bước {step_idx} (còn {int(rem_retry)}s) — chờ 4s và thử lại.",
                            )
                            await asyncio.sleep(4.0)
                            continue
                        traj.add_step(
                            source="system",
                            message=f"LLM timeout ({int(llm_cap)}s + swift/flash fallback) ở bước {step_idx} — dừng an toàn.",
                        )
                        break
                consecutive_llm_timeouts = 0
                if fallback_from:
                    traj.add_step(
                        source="system",
                        message=f"Fallback model ở bước {step_idx}: {fallback_from.split('/')[-1]} -> {active_model.split('/')[-1]} (timeout {int(llm_cap)}s).",
                    )
                last_turn_image_msgs = 0
                choice = resp.choices[0]
                finish_reason = getattr(choice, "finish_reason", None)
                msg = choice.message
                usage = getattr(resp, "usage", None)
                pt = int(getattr(usage, "prompt_tokens", 0) or 0)
                ct = int(getattr(usage, "completion_tokens", 0) or 0)
                total_in += pt
                total_out += ct
                resp_id = getattr(resp, "id", None)

                assistant_entry: dict[str, Any] = {"role": "assistant", "content": msg.content or ""}
                raw_tcs = msg.tool_calls or []
                if raw_tcs:
                    assistant_entry["tool_calls"] = [
                        {
                            "id": tc.id,
                            "type": "function",
                            "function": {"name": tc.function.name, "arguments": tc.function.arguments},
                        }
                        for tc in raw_tcs
                    ]
                messages.append(assistant_entry)

                if not raw_tcs:
                    traj.add_step(
                        source="agent",
                        model_name=active_model,
                        response_id=resp_id,
                        message=msg.content or "",
                        prompt_tokens=pt,
                        completion_tokens=ct,
                    )
                    messages.append({
                        "role": "user",
                        "content": "Hãy gọi công cụ (ví dụ `exec_python`, `extract_vision`, `read_file`, `run_bash`, `edit_file`, hoặc `finish`). Có thể gọi nhiều `read_file` độc lập trong cùng một lượt.",
                    })
                    continue

                traj_tcs: list[dict[str, Any]] = []
                traj_obs: list[dict[str, Any]] = []
                pending_images: list[tuple[str, str]] = []
                should_finish = False

                prefetched_reads: dict[str, tuple[str, list[tuple[str, str]], bool, int, int]] = {}
                if len(raw_tcs) >= 2 and all(t.function.name == "read_file" for t in raw_tcs):
                    read_jobs: list[tuple[str, dict[str, Any]]] = []
                    for t in raw_tcs:
                        try:
                            pa = json.loads(t.function.arguments or "{}")
                            if isinstance(pa, dict) and str(pa.get("path", "")).strip():
                                sig = f"read_file:{json.dumps(pa, sort_keys=True, ensure_ascii=False)}"
                                if recent_sigs.count(sig) < 2:
                                    read_jobs.append((t.id, pa))
                        except json.JSONDecodeError:
                            pass
                    if len(read_jobs) >= 2:
                        rem_read = max(5.0, TASK_SOFT_BUDGET_SEC - (time.monotonic() - t0))
                        res_list = await asyncio.gather(*(
                            self._unified_read_file(
                                environment, client, models["swift"], instruction, pa, failed_pdf_paths, summary_cache,
                                remaining_sec=rem_read,
                            )
                            for _, pa in read_jobs
                        ))
                        for (tid, _), rtuple in zip(read_jobs, res_list):
                            prefetched_reads[tid] = rtuple

                for tc in raw_tcs:
                    fn_name = tc.function.name
                    raw_args = tc.function.arguments or "{}"
                    try:
                        args = json.loads(raw_args)
                        if not isinstance(args, dict):
                            args = {}
                    except json.JSONDecodeError as je:
                        tool_text = f"Lỗi parse JSON arguments cho {fn_name}: {je}. Viết lệnh ngắn hơn, bỏ comment dài."
                        consecutive_errors += 1
                        escalate_next = True
                        traj_tcs.append({"tool_call_id": tc.id, "function_name": fn_name, "arguments": raw_args})
                        traj_obs.append({"content": tool_text})
                        messages.append({"role": "tool", "tool_call_id": tc.id, "content": tool_text})
                        continue

                    if _is_truncated_v4(finish_reason, fn_name, args):
                        tool_text = (
                            f"OUTPUT BỊ CẮT CỤT (finish_reason={finish_reason}) hoặc thiếu tham số bắt buộc ở `{fn_name}`. "
                            "Dùng `edit_file` nếu chỉ cần sửa đoạn ngắn."
                        )
                        consecutive_errors += 1
                        escalate_next = True
                        traj_tcs.append({"tool_call_id": tc.id, "function_name": fn_name, "arguments": args})
                        traj_obs.append({"content": tool_text})
                        messages.append({"role": "tool", "tool_call_id": tc.id, "content": tool_text})
                        continue

                    last_tool_name = fn_name
                    last_tool_args = args
                    traj_tcs.append({"tool_call_id": tc.id, "function_name": fn_name, "arguments": args})

                    if fn_name in ("gui_desktop", "x11_gui"):
                        args = self._normalize_gui_args(args)
                    call_sig = f"{fn_name}:{json.dumps(args, sort_keys=True, ensure_ascii=False)}"
                    recent_sigs.append(call_sig)
                    if len(recent_sigs) > 10:
                        recent_sigs.pop(0)
                    if fn_name not in ("gui_desktop", "x11_gui", "view_image", "finish") and recent_sigs.count(call_sig) >= 3:
                        tool_text = f"CHẶN LẶP LỆNH: `{fn_name}` với tham số giống hệt đã gọi >=3 lần. Hãy đổi hướng."
                        consecutive_errors += 1
                        escalate_next = True
                        traj_obs.append({"content": tool_text})
                        messages.append({"role": "tool", "tool_call_id": tc.id, "content": tool_text})
                        noise_indices.add(len(messages) - 1)
                        continue

                    pin_this = False
                    immutable_this = False
                    noise_this = False

                    if fn_name == "pin_fact":
                        pkey = str(args.get("key", "") or "").strip().lower()
                        if bool(args.get("delete")):
                            if pkey and pkey in pinned_key_to_idx:
                                old_idx = pinned_key_to_idx.pop(pkey)
                                immutable_indices.discard(old_idx)
                                noise_indices.add(old_idx)
                                if 0 <= old_idx < len(messages):
                                    messages[old_idx]["content"] = f"[pin_fact cho key='{pkey}' đã bị xóa]"
                                ws_index.pin_keys = [k for k in ws_index.pin_keys if k != pkey]
                                tool_text = f"Đã xóa pin_fact key='{pkey}'."
                                ws_index.record_action(step_idx, f"pin_fact del '{pkey}' => OK")
                            else:
                                tool_text = f"Không tìm thấy pin_fact key='{pkey}' để xóa."
                                ws_index.record_action(step_idx, f"pin_fact del '{pkey}' => miss")
                            consecutive_errors = 0
                        else:
                            raw_fact = str(args.get("fact", "")).strip()
                            fact = raw_fact[:PIN_FACT_MAX_CHARS]
                            if fact:
                                if pkey and pkey in pinned_key_to_idx:
                                    old_idx = pinned_key_to_idx[pkey]
                                    immutable_indices.discard(old_idx)
                                    noise_indices.add(old_idx)
                                    if 0 <= old_idx < len(messages):
                                        messages[old_idx]["content"] = f"[pin_fact cũ cho key='{pkey}' đã được thay thế]"
                                pinned_facts.append(fact)
                                ws_index.record_pin_key(pkey)
                                progress_epoch += 1
                                last_progress_step = step_idx
                                fact_low = fact.lower()
                                if pkey in ("policy", "quy_che", "rule", "rules") or any(
                                    kw in fact_low for kw in ("quy chế", "quy_che", "policy", "điều khoản", "hạn mức")
                                ):
                                    policy_pinned = True
                                    if last_gui_img_sig and last_gui_img_sig in screen_id_map:
                                        pdf_screen_sids.add(screen_id_map[last_gui_img_sig])
                                if pkey == "plan":
                                    plan_pinned = True
                                immutable_this = True
                            trunc_note = (
                                f"\nLƯU Ý: đã cắt ({len(raw_fact)} -> {PIN_FACT_MAX_CHARS}). Hãy tách sang `key` khác nếu cần."
                                if len(raw_fact) > PIN_FACT_MAX_CHARS else ""
                            )
                            tool_text = f"Đã ghim quy tắc #{len(pinned_facts)}" + (f" (key='{pkey}')" if pkey else "") + f": {fact}{trunc_note}"
                            ws_index.record_action(step_idx, f"pin_fact '{pkey or 'default'}' => {_result_gist(fact, 38)}")
                            consecutive_errors = 0

                    elif fn_name == "read_file":
                        rp = str(args.get("path", "")).strip()
                        is_static_rf = (
                            bool(rp)
                            and not rp.lower().endswith(BINARY_IMAGE_EXTS)
                            and rp != TRANSCRIPT_PATH
                            and rp.startswith(("/app/files/", "/app/du_lieu_cu/", "/tmp/work/ocr/", "/tmp/work/outputs/cmd_"))
                        )
                        rf_key = (
                            rp,
                            _safe_int(args.get("page_start"), 1),
                            _safe_int(args.get("page_end"), 0),
                            _safe_int(args.get("start_line"), 1),
                            _safe_int(args.get("max_lines"), 400),
                            str(args.get("sheet") or ""),
                            str(args.get("query") or "").strip().lower(),
                            bool(args.get("summarize", False)),
                        )
                        if is_static_rf and rf_key in read_file_cache:
                            prev_step_rf, prev_txt_rf, prev_ok_rf = read_file_cache[rf_key]
                            short_prev = _head_tail(prev_txt_rf, 3200, head_ratio=0.6) if len(prev_txt_rf) > 3200 else prev_txt_rf
                            tool_text = f"[ĐÃ ĐỌC `{rp}` Ở BƯỚC {prev_step_rf} — KHÔNG ĐỌC LẶP; dùng lại trích yếu đầu/cuối dưới đây hoặc xử lý bằng `exec_python`]\n{short_prev}"
                            imgs, ok, sp, sc = [], prev_ok_rf, 0, 0
                        elif tc.id in prefetched_reads:
                            tool_text, imgs, ok, sp, sc = prefetched_reads[tc.id]
                            if is_static_rf and ok:
                                read_file_cache[rf_key] = (step_idx, tool_text, ok)
                        else:
                            rem_rf = max(5.0, TASK_SOFT_BUDGET_SEC - (time.monotonic() - t0))
                            tool_text, imgs, ok, sp, sc = await self._unified_read_file(
                                environment, client, models["swift"], instruction, args, failed_pdf_paths, summary_cache,
                                remaining_sec=rem_rf,
                            )
                            if is_static_rf and ok:
                                read_file_cache[rf_key] = (step_idx, tool_text, ok)
                        total_in += sp
                        total_out += sc
                        ws_index.record_action(step_idx, f"read_file {os.path.basename(rp) or rp} => {'OK' if ok else 'ERR'}: {_result_gist(tool_text, 40)}")
                        for lbl, du in imgs:
                            pending_images.append((lbl, du))
                            saw_image_next = True
                        consecutive_errors = 0 if ok else consecutive_errors + 1
                        if ok and rp and not rp.lower().endswith(BINARY_IMAGE_EXTS) and not bool(args.get("summarize")):
                            read_file_counts[rp] = read_file_counts.get(rp, 0) + 1
                            if read_file_counts[rp] >= 3:
                                tool_text += (
                                    f"\n\n⚠️ ĐÃ ĐỌC `{rp}` {read_file_counts[rp]} LẦN. "
                                    "Dừng đọc phân trang thủ công — hãy viết 1 script Python ngắn (lọc/regex/tổng hợp bằng `vnpt_kit`) "
                                    "để xử lý toàn bộ tệp trong 1 lượt."
                                )
                        if ok and (bool(args.get("summarize")) or any(kw in rp.lower() for kw in POLICY_KEYWORDS)):
                            pin_this = True
                        elif (
                            ok
                            and len(tool_text) > 1200
                            and not ws_index.pin_keys
                            and not rp.lower().endswith(BINARY_IMAGE_EXTS)
                            and "/tmp/work/outputs/cmd_" not in rp
                            and rp != TRANSCRIPT_PATH
                        ):
                            tool_text += "\n[Gợi ý: nếu tệp chứa quy tắc/số liệu cần dùng lại, gọi pin_fact(key, fact) để không bị nén mất.]"

                    elif fn_name == "exec_python":
                        _py_blk_msg, _py_blk_ep, _py_pass_note = _resolve_answer_json_verify_gate(
                            is_gui_task=(has_gui_api or has_x11),
                            gui_mutated_since_verify=gui_mutated_since_verify,
                            gui_verify_epoch=gui_verify_epoch,
                            gui_verify_blocked_epoch=gui_verify_blocked_epoch,
                            elapsed=time.monotonic() - t0,
                            gui_submit_like_count=gui_submit_like_count,
                            fn_name=fn_name,
                            args=args,
                        )
                        if _py_blk_msg:
                            gui_verify_blocked_epoch = _py_blk_ep
                            gui_verify_blocked_once = True
                            tool_text = _py_blk_msg
                            ws_index.record_action(step_idx, "exec_python answer.json soft-blocked pending GUI verify")
                            consecutive_errors = 0
                        else:
                            rem_py = max(5.0, TASK_SOFT_BUDGET_SEC - (time.monotonic() - t0))
                            prev_muts = len(ws_index.mutations)
                            tool_text, ok_py, noise_py, cmd_counter, mutations_line_count = await self._exec_python(
                                environment,
                                args,
                                remaining_sec=rem_py,
                                finalize_mode=finalize_mode,
                                step_idx=step_idx,
                                cmd_counter=cmd_counter,
                                ws_index=ws_index,
                                recent_sigs=recent_sigs,
                                mutations_line_count=mutations_line_count,
                                failed_pdf_paths=failed_pdf_paths,
                                global_pdf_tripped=global_pdf_tripped,
                            )
                            if _py_pass_note:
                                tool_text += _py_pass_note
                            noise_this = noise_py
                            if has_gui_api and not api_map and any(
                                k in tool_text for k in (
                                    "No address associated with hostname",
                                    "Temporary failure in name resolution",
                                    "Connection refused",
                                    "Remote end closed connection",
                                )
                            ):
                                _m_host = re.search(r"https?://([^/:\s'\"<>]+)", tool_text)
                                if _m_host:
                                    ws_index.record_blocked_host(_m_host.group(1))
                                tool_text += (
                                    "\n⚠️ MẠNG BACKEND BỊ CÔ LẬP: Đừng dò HTTP/socket/`/etc/hosts`/`ip route` nữa "
                                    "— mọi thao tác phải đi qua `gui_desktop`."
                                )
                            if ok_py:
                                consecutive_errors = 0
                                recent_err_outs.clear()
                                if _is_answer_json_write_call(fn_name, args):
                                    progress_epoch += 1
                                    last_progress_step = step_idx
                                    last_answer_write_step = step_idx
                                if len(ws_index.mutations) > prev_muts or "[Đầu ra /app/output]:" in tool_text:
                                    pin_this = True
                            else:
                                consecutive_errors += 1

                    elif fn_name == "extract_vision":
                        rem_vis = max(5.0, TASK_SOFT_BUDGET_SEC - (time.monotonic() - t0))
                        tool_text, ok_vis, vpt, vct = await self._extract_vision(
                            environment,
                            client,
                            models,
                            args,
                            remaining_sec=rem_vis,
                            vision_cache=vision_cache,
                            ws_index=ws_index,
                            ocr_file_index=ocr_file_index,
                            reocr_counts=reocr_counts,
                            read_file_cache=read_file_cache,
                        )
                        total_in += vpt
                        total_out += vct
                        n_paths = len(args.get("paths") or []) if isinstance(args.get("paths"), list) else 0
                        ws_index.record_action(step_idx, f"extract_vision ({n_paths}p) => {'OK' if ok_vis else 'ERR'}: {_result_gist(tool_text, 36)}")
                        if ok_vis:
                            consecutive_errors = 0
                            pin_this = True
                        else:
                            consecutive_errors += 1
                            noise_this = True

                    elif fn_name == "run_bash":
                        cmd_counter += 1
                        cmd = str(args.get("command", ""))
                        _bash_blk_msg, _bash_blk_ep, _bash_pass_note = _resolve_answer_json_verify_gate(
                            is_gui_task=(has_gui_api or has_x11),
                            gui_mutated_since_verify=gui_mutated_since_verify,
                            gui_verify_epoch=gui_verify_epoch,
                            gui_verify_blocked_epoch=gui_verify_blocked_epoch,
                            elapsed=time.monotonic() - t0,
                            gui_submit_like_count=gui_submit_like_count,
                            fn_name=fn_name,
                            args=args,
                        )
                        if _bash_blk_msg:
                            gui_verify_blocked_epoch = _bash_blk_ep
                            gui_verify_blocked_once = True
                            tool_text = _bash_blk_msg
                            ws_index.record_action(step_idx, "run_bash answer.json soft-blocked pending GUI verify")
                            consecutive_errors = 0
                            traj_obs.append({"content": tool_text})
                            messages.append({"role": "tool", "tool_call_id": tc.id, "content": tool_text})
                            continue
                        blocked_msg, mut_fp = _check_bash_guards(
                            cmd, failed_pdf_paths, global_pdf_tripped, completed_mutation_fps, uncertain_mutation_fps,
                        )
                        if blocked_msg:
                            tool_text = blocked_msg
                            consecutive_errors += 1
                            noise_this = True
                        else:
                            remaining = TASK_SOFT_BUDGET_SEC - (time.monotonic() - t0)
                            cap = 10 if finalize_mode else 60
                            tsec = _cap_timeout(args.get("timeout_sec"), remaining, default=min(45, cap), hard_cap=cap)
                            rc, out, err = await self._exec(environment, cmd, timeout_sec=tsec)
                            combined = out + (f"\n[STDERR]\n{err}" if err else "")
                            if rc == 124 and any(kw in cmd.lower() for kw in PDF_EXTRACT_KEYWORDS):
                                pdfs = _extract_pdf_paths(cmd)
                                if pdfs:
                                    failed_pdf_paths.update(pdfs)
                                else:
                                    global_pdf_tripped = True
                            if len(combined) > MAX_TOOL_OUT_CHARS:
                                if "/tmp/work/outputs/cmd_" in cmd:
                                    combined = _truncate(combined)
                                else:
                                    overflow_path = f"/tmp/work/outputs/cmd_{cmd_counter}.txt"
                                    trunc_tail = f" (đã cắt {MAX_SAVED_OUTPUT_CHARS}/{len(combined)} ký tự)" if len(combined) > MAX_SAVED_OUTPUT_CHARS else ""
                                    await self._upload_text(environment, overflow_path, combined[:MAX_SAVED_OUTPUT_CHARS])
                                    ws_index.record_overflow(overflow_path, len(combined))
                                    combined = _truncate(combined) + f"\n(Bản đầy đủ{trunc_tail} tại {overflow_path} — dùng `read_file`/`query`, KHÔNG `cat`.)"
                            tool_text = f"exit_code={rc}\n{combined.strip() or '(empty output)'}"
                            soft_api_err = _is_soft_html_or_api_error(rc, combined)
                            cmd_l = cmd.lower()
                            is_fnf = "filenotfounderror" in combined.lower() or "no such file or directory" in combined.lower()
                            check_mut_file = rc == 0 and any(tok in cmd_l for tok in ("python", "vnpt_kit", "post", "put", "patch", "delete"))
                            need_file_sync = (rc == 0 and any(tok in cmd_l for tok in (">", "-o ", "--output", "tee ", "open(", "write_text", "write_bytes", "to_excel", "to_csv", "cp ", "mv ", "pdftoppm", "save("))) or is_fnf
                            if need_file_sync or check_mut_file:
                                start_ml = max(1, mutations_line_count + 1)
                                sync_parts: list[str] = []
                                if need_file_sync:
                                    sync_parts.append(
                                        "find /app/output -type f -printf 'F=%T@ %p\\n' 2>/dev/null | sort -rn | head -n 6; "
                                        "find /tmp -maxdepth 2 -type f -printf 'F=%T@ %p\\n' 2>/dev/null | sort -rn | head -n 8"
                                    )
                                if check_mut_file:
                                    sync_parts.append(
                                        f"if [ -f /tmp/work/writes.jsonl ]; then tail -n +{start_ml} /tmp/work/writes.jsonl 2>/dev/null | head -n 50 | sed 's/^/MUT=/'; fi"
                                    )
                                _, sync_out, _ = await self._exec(environment, "; ".join(sync_parts), timeout_sec=5)
                                real_paths: list[str] = []
                                bash_muts: list[str] = []
                                for ln in (sync_out or "").splitlines():
                                    if ln.startswith("F="):
                                        parts_f = ln[2:].split(" ", 1)
                                        if len(parts_f) == 2 and parts_f[1].strip():
                                            real_paths.append(parts_f[1].strip())
                                    elif ln.startswith("MUT="):
                                        ml = ln[4:].strip()
                                        if ml:
                                            bash_muts.append(ml)
                                if real_paths:
                                    ws_index.sync_real_files(real_paths, step_idx)
                                if is_fnf:
                                    tool_text += ws_index.file_hint()
                                    tool_text += ws_index.suggest_similar_paths(combined)
                                if bash_muts:
                                    mutations_line_count += len(bash_muts)
                                    receipt_b = format_mutation_receipts("\n".join(bash_muts))
                                    if receipt_b:
                                        tool_text += f"\n{receipt_b}"
                                    for ml in bash_muts:
                                        try:
                                            rec = json.loads(ml)
                                            st = rec.get("status")
                                            if isinstance(st, int) and 200 <= st < 400:
                                                ws_index.record_mutation(step_idx, f"{rec.get('method', 'POST')} {rec.get('url', '')}", 0)
                                        except ValueError:
                                            pass
                            if "server is already active" in combined.lower() and "xvfb" in cmd_l:
                                tool_text += "\nGỢI Ý X11: `DISPLAY=:99` đã chạy sẵn — KHÔNG khởi động lại `Xvfb`; dùng `x11_gui` trực tiếp."
                            ws_index.record_action(step_idx, f"bash rc={rc} {cmd[:30]} => {_result_gist(combined, 42)}")
                            tool_text += _timeout_hint(cmd_l, rc)
                            tool_text += _error_hint(combined)
                            if has_gui_api and not api_map and any(
                                k in tool_text for k in (
                                    "No address associated with hostname",
                                    "Temporary failure in name resolution",
                                    "Connection refused",
                                    "Remote end closed connection",
                                )
                            ):
                                _m_host = re.search(r"https?://([^/:\s'\"<>]+)", tool_text)
                                if _m_host:
                                    ws_index.record_blocked_host(_m_host.group(1))
                                tool_text += (
                                    "\n⚠️ MẠNG BACKEND BỊ CÔ LẬP: Đừng dò HTTP/socket/`/etc/hosts`/`ip route` nữa "
                                    "— mọi thao tác phải đi qua `gui_desktop`."
                                )
                            if any(kw in cmd_l for kw in MUTATION_KEYWORDS) and rc == 0 and not soft_api_err:
                                ws_index.record_mutation(step_idx, cmd, rc, combined)
                                if mut_fp:
                                    completed_mutation_fps.add(mut_fp)
                                    uncertain_mutation_fps.discard(mut_fp)
                            elif mut_fp and rc == 124:
                                uncertain_mutation_fps.add(mut_fp)
                            elif rc == 0 and not mut_fp and HTTP_READ_RE.search(cmd) and uncertain_mutation_fps:
                                uncertain_mutation_fps.clear()
                            if rc != 0 or soft_api_err:
                                consecutive_errors += 1
                                err_sig = re.sub(r"\s+", " ", combined.strip())[:160]
                                recent_err_outs.append(err_sig)
                                if len(recent_err_outs) > 6:
                                    recent_err_outs.pop(0)
                                if recent_err_outs.count(err_sig) >= 3:
                                    tool_text += "\nCẢNH BÁO LẶP LỖI: cùng một lỗi đã lặp >=3 lần. DỪNG đoán mò."
                                    escalate_next = True
                                    pro_cooldown = 1
                                    noise_this = True
                            else:
                                norm_cmd = re.sub(r"\s+", " ", cmd.strip())
                                is_mut = any(kw in cmd_l for kw in MUTATION_KEYWORDS)
                                is_http_read = bool(HTTP_READ_RE.search(cmd))
                                if not is_mut and not is_http_read and len(norm_cmd) >= 12:
                                    prev_step = ok_cmd_steps.get(norm_cmd)
                                    if prev_step is not None:
                                        tool_text += f"\nCẢNH BÁO LẶP LỆNH: bạn đã chạy lệnh giống hệt này ở bước {prev_step} (exit_code=0). KHÔNG lặp lại — chuyển sang bước tính toán/ghi kết quả."
                                    else:
                                        ok_cmd_steps[norm_cmd] = step_idx
                                        if len(ok_cmd_steps) > 40:
                                            ok_cmd_steps.pop(next(iter(ok_cmd_steps)))
                                consecutive_errors = 0
                                recent_err_outs.clear()
                                if _is_answer_json_write_call(fn_name, args):
                                    last_answer_write_step = step_idx
                            if _bash_pass_note:
                                tool_text += _bash_pass_note
                            if rc != 0 or soft_api_err or cmd_l.lstrip().startswith(NOISE_CMD_PREFIXES):
                                noise_this = True
                            elif any(kw in cmd_l for kw in MUTATION_KEYWORDS) or any(kw in cmd_l for kw in SCHEMA_CMD_KEYWORDS):
                                pin_this = True

                    elif fn_name == "write_file":
                        p = str(args.get("path", ""))
                        content = str(args.get("content", ""))
                        _wf_blk_msg, _wf_blk_ep, _wf_pass_note = _resolve_answer_json_verify_gate(
                            is_gui_task=(has_gui_api or has_x11),
                            gui_mutated_since_verify=gui_mutated_since_verify,
                            gui_verify_epoch=gui_verify_epoch,
                            gui_verify_blocked_epoch=gui_verify_blocked_epoch,
                            elapsed=time.monotonic() - t0,
                            gui_submit_like_count=gui_submit_like_count,
                            fn_name=fn_name,
                            args=args,
                        )
                        if _wf_blk_msg:
                            gui_verify_blocked_epoch = _wf_blk_ep
                            gui_verify_blocked_once = True
                            tool_text = _wf_blk_msg
                            ws_index.record_action(step_idx, "write_file answer.json soft-blocked pending GUI verify")
                            consecutive_errors = 0
                        elif await self._is_protected_in_container(environment, p):
                            tool_text = f"CHẶN GHI TỆP GỐC (g.gate): `{p}` nằm trong thư mục dữ liệu gốc được bảo vệ."
                            consecutive_errors += 1
                            noise_this = True
                        else:
                            try:
                                await self._upload_text(environment, p, content)
                                nbytes = len(content.encode("utf-8"))
                                ws_index.record_file(p, f"{nbytes}B, bước {step_idx}")
                                ws_index.record_action(step_idx, f"write_file {p} ({nbytes}B)")
                                if _is_answer_json_write_call(fn_name, args):
                                    progress_epoch += 1
                                    last_progress_step = step_idx
                                    last_answer_write_step = step_idx
                                _bname = os.path.basename(p)
                                recent_sigs[:] = [s for s in recent_sigs if p not in s and (len(_bname) < 4 or _bname not in s)]
                                syn_err = _check_py_syntax(p, content)
                                if syn_err:
                                    tool_text = f"WROTE {p} {nbytes}B\n{syn_err}"
                                    consecutive_errors += 1
                                else:
                                    tool_text = f"WROTE {p} {nbytes}B"
                                    if p.lower().endswith("answer.json"):
                                        tool_text += _warn_suspicious_money_scale(content, instruction + " " + " ".join(pinned_facts))
                                    if _wf_pass_note:
                                        tool_text += _wf_pass_note
                                    consecutive_errors = 0
                                    vcmd = str(args.get("verify_cmd") or "").strip()
                                    if vcmd:
                                        blk_v, vmut_fp = _check_bash_guards(vcmd, failed_pdf_paths, global_pdf_tripped, completed_mutation_fps, uncertain_mutation_fps)
                                        if blk_v:
                                            tool_text += f"\nVERIFY_BLOCKED: {blk_v}"
                                        else:
                                            rem_v = TASK_SOFT_BUDGET_SEC - (time.monotonic() - t0)
                                            vcap = 10 if finalize_mode else 20
                                            vt = _cap_timeout(vcap, rem_v, default=vcap, hard_cap=vcap)
                                            vrc, vout, verr = await self._exec(environment, vcmd, timeout_sec=vt)
                                            vbody = (vout + (f"\n[STDERR]\n{verr}" if verr else "")).strip() or "(empty output)"
                                            vsoft = _is_soft_html_or_api_error(vrc, vbody)
                                            vcmd_l = vcmd.lower()
                                            if any(kw in vcmd_l for kw in MUTATION_KEYWORDS) and vrc == 0 and not vsoft:
                                                ws_index.record_mutation(step_idx, vcmd, vrc, vbody)
                                                if vmut_fp:
                                                    completed_mutation_fps.add(vmut_fp)
                                                    uncertain_mutation_fps.discard(vmut_fp)
                                            elif vmut_fp and vrc == 124:
                                                uncertain_mutation_fps.add(vmut_fp)
                                            elif vrc == 0 and not vmut_fp and HTTP_READ_RE.search(vcmd) and uncertain_mutation_fps:
                                                uncertain_mutation_fps.clear()
                                            if vrc == 124 and any(kw in vcmd_l for kw in PDF_EXTRACT_KEYWORDS):
                                                failed_pdf_paths.update(_extract_pdf_paths(vcmd))
                                            ws_index.record_action(step_idx, f"verify rc={vrc} {vcmd[:30]} => {_result_gist(vbody, 40)}")
                                            extra_v = _error_hint(vbody)
                                            if "filenotfounderror" in vbody.lower() or "no such file or directory" in vbody.lower():
                                                extra_v += ws_index.suggest_similar_paths(vbody)
                                            tool_text += f"\nVERIFY exit_code={vrc}\n{_truncate(vbody, 1500)}{extra_v}"
                                            if vrc != 0 or vsoft:
                                                consecutive_errors += 1
                            except Exception as we:
                                tool_text = f"Lỗi ghi tệp {p}: {we}"
                                consecutive_errors += 1

                    elif fn_name == "edit_file":
                        p = str(args.get("path", ""))
                        _ef_blk_msg, _ef_blk_ep, _ef_pass_note = _resolve_answer_json_verify_gate(
                            is_gui_task=(has_gui_api or has_x11),
                            gui_mutated_since_verify=gui_mutated_since_verify,
                            gui_verify_epoch=gui_verify_epoch,
                            gui_verify_blocked_epoch=gui_verify_blocked_epoch,
                            elapsed=time.monotonic() - t0,
                            gui_submit_like_count=gui_submit_like_count,
                            fn_name=fn_name,
                            args=args,
                        )
                        if _ef_blk_msg:
                            gui_verify_blocked_epoch = _ef_blk_ep
                            gui_verify_blocked_once = True
                            tool_text = _ef_blk_msg
                            ws_index.record_action(step_idx, "edit_file answer.json soft-blocked pending GUI verify")
                            consecutive_errors = 0
                        elif await self._is_protected_in_container(environment, p):
                            tool_text = f"CHẶN SỬA TỆP GỐC (g.gate): `{p}` nằm trong thư mục dữ liệu gốc được bảo vệ."
                            consecutive_errors += 1
                            noise_this = True
                        else:
                            ok, info = await self._edit_file(
                                environment,
                                p,
                                str(args.get("target", "")),
                                str(args.get("replacement", "")),
                                edits=args.get("edits") if isinstance(args.get("edits"), list) else None,
                            )
                            if ok:
                                ws_index.record_file(p, f"đã sửa bước {step_idx}")
                                ws_index.record_action(step_idx, f"edit_file {p} -> OK")
                                if _is_answer_json_write_call(fn_name, args):
                                    progress_epoch += 1
                                    last_progress_step = step_idx
                                    last_answer_write_step = step_idx
                                _bname = os.path.basename(p)
                                recent_sigs[:] = [s for s in recent_sigs if p not in s and (len(_bname) < 4 or _bname not in s)]
                                syn_err = None
                                if p.lower().endswith(".py"):
                                    crc, _, cerr = await self._exec(
                                        environment,
                                        f"python3 -m py_compile {shlex.quote(p)}",
                                        timeout_sec=10,
                                    )
                                    if crc != 0:
                                        syn_err = f"CẢNH BÁO CÚ PHÁP PYTHON: {_truncate(cerr.strip(), 300)}. Hãy sửa ngay trước khi chạy."
                                if syn_err:
                                    tool_text = f"EDITED {info}\n{syn_err}"
                                    consecutive_errors += 1
                                else:
                                    tool_text = f"EDITED {info}"
                                    if _ef_pass_note:
                                        tool_text += _ef_pass_note
                                    consecutive_errors = 0
                                    vcmd = str(args.get("verify_cmd") or "").strip()
                                    if vcmd:
                                        blk_v, vmut_fp = _check_bash_guards(vcmd, failed_pdf_paths, global_pdf_tripped, completed_mutation_fps, uncertain_mutation_fps)
                                        if blk_v:
                                            tool_text += f"\nVERIFY_BLOCKED: {blk_v}"
                                        else:
                                            rem_v = TASK_SOFT_BUDGET_SEC - (time.monotonic() - t0)
                                            vcap = 10 if finalize_mode else 20
                                            vt = _cap_timeout(vcap, rem_v, default=vcap, hard_cap=vcap)
                                            vrc, vout, verr = await self._exec(environment, vcmd, timeout_sec=vt)
                                            vbody = (vout + (f"\n[STDERR]\n{verr}" if verr else "")).strip() or "(empty output)"
                                            vsoft = _is_soft_html_or_api_error(vrc, vbody)
                                            vcmd_l = vcmd.lower()
                                            if any(kw in vcmd_l for kw in MUTATION_KEYWORDS) and vrc == 0 and not vsoft:
                                                ws_index.record_mutation(step_idx, vcmd, vrc, vbody)
                                                if vmut_fp:
                                                    completed_mutation_fps.add(vmut_fp)
                                                    uncertain_mutation_fps.discard(vmut_fp)
                                            elif vmut_fp and vrc == 124:
                                                uncertain_mutation_fps.add(vmut_fp)
                                            elif vrc == 0 and not vmut_fp and HTTP_READ_RE.search(vcmd) and uncertain_mutation_fps:
                                                uncertain_mutation_fps.clear()
                                            if vrc == 124 and any(kw in vcmd_l for kw in PDF_EXTRACT_KEYWORDS):
                                                failed_pdf_paths.update(_extract_pdf_paths(vcmd))
                                            ws_index.record_action(step_idx, f"verify rc={vrc} {vcmd[:30]} => {_result_gist(vbody, 40)}")
                                            extra_v = _error_hint(vbody)
                                            if "filenotfounderror" in vbody.lower() or "no such file or directory" in vbody.lower():
                                                extra_v += ws_index.suggest_similar_paths(vbody)
                                            tool_text += f"\nVERIFY exit_code={vrc}\n{_truncate(vbody, 1500)}{extra_v}"
                                            if vrc != 0 or vsoft:
                                                consecutive_errors += 1
                            else:
                                tool_text = f"Lỗi edit_file {p}: {info}"
                                consecutive_errors += 1
                                noise_this = True

                    elif fn_name == "view_image":
                        p = str(args.get("path", "")).strip()
                        prev_ocr_hp = next((v[2] for k, v in ocr_file_index.items() if k[0] == p and v[0]), None)
                        vi_cnt = view_image_counts.get(p, 0)
                        if prev_ocr_hp and vi_cnt >= 1:
                            tool_text = (
                                f"CHẶN `view_image` LẶP: `{p}` đã OCR v-pro (lưu tại `{prev_ocr_hp}`) và đã xem trực tiếp {vi_cnt} lần. "
                                f"Hãy đọc `{prev_ocr_hp}` bằng `exec_python`/`read_file` thay vì mở lại ảnh."
                            )
                            ws_index.record_action(step_idx, f"view_image blocked repeat {os.path.basename(p) or p}")
                            consecutive_errors = 0
                            noise_this = True
                        else:
                            data_url, info = await self._read_image_data_url(environment, p, max_dim=_safe_int(args.get("max_dim"), 1280))
                            crop_cfg = args.get("crop")
                            if data_url and isinstance(crop_cfg, dict) and data_url.startswith("data:image/png;base64,"):
                                try:
                                    raw_png = base64.b64decode(data_url[len("data:image/png;base64,") :])
                                    cr_bytes, cr_box, cr_ok = crop_png_region(
                                        raw_png,
                                        _coord_int(crop_cfg.get("x"), 0),
                                        _coord_int(crop_cfg.get("y"), 0),
                                        _coord_int(crop_cfg.get("w"), 200),
                                        _coord_int(crop_cfg.get("h"), 200),
                                    )
                                    if cr_ok:
                                        data_url = "data:image/png;base64," + base64.b64encode(cr_bytes).decode("ascii")
                                        info = f"{info} [crop 1:1 box={cr_box} bytes={len(cr_bytes)}]"
                                except Exception:
                                    pass
                            tool_text = info
                            if data_url:
                                view_image_counts[p] = vi_cnt + 1
                                if view_image_counts[p] >= 2:
                                    tool_text += f"\n(Lưu ý: đã xem `{p}` {view_image_counts[p]} lần — hãy ghi nhận thông tin bằng `pin_fact` để không xem lặp.)"
                                pending_images.append((p, data_url))
                                saw_image_next = True
                                consecutive_errors = 0
                                ws_index.record_action(step_idx, f"view_image {os.path.basename(p) or p} => OK")
                            else:
                                consecutive_errors += 1
                                ws_index.record_action(step_idx, f"view_image {os.path.basename(p) or p} => ERR")

                    elif fn_name == "gui_desktop":
                        if surf_probed and not has_gui_api:
                            tool_text = (
                                "KHÔNG CÓ `gui_desktop` trong container này (`/app/.gui_token` không tồn tại khi dò đầu bài). "
                                "Đừng gọi lại `gui_desktop` — hãy dùng `exec_python` / `run_bash` / HTTP API (`vnpt_kit.HttpSession`)."
                            )
                            ws_index.record_action(step_idx, "gui_desktop blocked (no gui_token)")
                            consecutive_errors += 1
                            noise_this = True
                        else:
                            args = self._normalize_gui_args(args)
                            cur_gui_xy = _extract_last_click_xy(args)
                            raw_actions_g = args.get("actions")
                            if isinstance(raw_actions_g, list) and len(raw_actions_g) > 12:
                                args = {**args, "actions": raw_actions_g[:12]}
                                raw_actions_g = args["actions"]
                            seq_g = _parse_actions_arg(raw_actions_g) or [args]
                            if _should_soft_block_reload(
                                seq_g,
                                step_idx=step_idx,
                                last_type_step=last_type_step,
                                reload_warned_for_type=reload_warned_for_type,
                                last_type_submitted=last_type_submitted,
                                gui_mutated_since_verify=gui_mutated_since_verify,
                                in_error_or_loop=gui_in_error_or_loop,
                            ):
                                reload_warned_for_type = last_type_step
                                tool_text = (
                                    "Vừa nhập form — bấm `ctrl+r`/`f5` sẽ mất nội dung chưa lưu. "
                                    "Xác nhận gửi/lưu trước, hoặc gọi lại nếu thực sự muốn tải lại."
                                )
                                ws_index.record_action(step_idx, "gui_desktop reload soft-blocked after type")
                                consecutive_errors = 0
                                traj_obs.append({"content": tool_text})
                                messages.append({"role": "tool", "tool_call_id": tc.id, "content": tool_text})
                                continue
                            is_action_g = bool(raw_actions_g) or str(args.get("type") or args.get("action") or "screenshot").strip().lower() != "screenshot"
                            is_single_scroll_g = (
                                not raw_actions_g and str(args.get("type") or args.get("action") or "") == "scroll"
                            )
                            consec_single_scroll = consec_single_scroll + 1 if is_single_scroll_g else 0
                            same_state_hits_g = 0
                            pingpong_hits_g = 0
                            if cur_gui_xy is not None:
                                for st_img, _, st_xy in recent_gui_states[-10:]:
                                    if (
                                        st_xy is not None
                                        and abs(cur_gui_xy[0] - st_xy[0]) <= 15
                                        and abs(cur_gui_xy[1] - st_xy[1]) <= 15
                                    ):
                                        pingpong_hits_g += 1
                                        if last_gui_img_sig is not None and st_img == last_gui_img_sig:
                                            same_state_hits_g += 1
                            row_band_hits_g = _count_gui_row_band_hits(cur_gui_xy, recent_gui_states)
                            if same_state_hits_g >= 2 or pingpong_hits_g >= 4 or row_band_hits_g >= 4:
                                if row_band_hits_g >= 4 and same_state_hits_g < 2 and pingpong_hits_g < 4:
                                    tool_text = (
                                        f"CHẶN LẶP DÒNG `y≈{cur_gui_xy[1]}` ({row_band_hits_g}/6 lượt gần nhất trượt ngang quanh cùng dòng ±10px). "
                                        "Không đổi `x` mò trên dòng này nữa: (1) dùng `Ctrl+F` gõ mã phiếu/nút rồi `Enter`/`Tab`; "
                                        "(2) hoặc cuộn nhẹ / chụp màn hình kiểm tra lại tọa độ `y` thật (thường lệch dòng). Cập nhật `key='plan'` trước khi thử hướng mới."
                                    )
                                else:
                                    tool_text = (
                                        f"CHẶN LẶP GUI: bạn đã click quanh {cur_gui_xy} (±15px) {max(same_state_hits_g, pingpong_hits_g)} lần "
                                        "(trùng màn hình hoặc lặp qua lại). Hãy đổi sang phím `PageDown`/`End`/`Ctrl+F`/`Tab`, gộp `actions`, hoặc kiểm tra cửa sổ/tab khác."
                                    )
                                ws_index.record_gui_click(step_idx, args, outcome="CHẶN LẶP", is_noop_or_loop=True)
                                ws_index.record_action(step_idx, f"gui_desktop blocked repeat {cur_gui_xy}")
                                escalate_next = True
                                pro_cooldown = 3
                                consecutive_errors += 1
                                traj_obs.append({"content": tool_text})
                                messages.append({"role": "tool", "tool_call_id": tc.id, "content": tool_text})
                                continue
                            need_shot_g = bool(args.get("take_screenshot", True)) or any(
                                str(a.get("action") or a.get("type") or "") == "screenshot" for a in seq_g
                            )
                            rem_gui = max(5.0, TASK_SOFT_BUDGET_SEC - (time.monotonic() - t0))
                            cap_gui = min(15.0 if finalize_mode else 45.0, rem_gui)
                            raw_hash_g: list[str] = []
                            thumb_g: list[bytes] = []
                            frame_g: list[tuple[int, int, bytes]] = []
                            roi_diff_g: list[float] = []
                            roi_stats_g: list[tuple[float, float]] = []
                            ov_ms_g: list[float] = []
                            raw_bytes_g: list[bytes] | None = [] if gui_trace_dir else None
                            grid_bytes_g: list[bytes] | None = [] if gui_trace_dir else None
                            stitch_bytes_g: list[bytes] | None = [] if gui_trace_dir else None
                            try:
                                tool_text, data_url = await asyncio.wait_for(
                                    self._run_gui_desktop(
                                        environment,
                                        args,
                                        click_xy=cur_gui_xy or last_gui_click_xy,
                                        raw_hash_out=raw_hash_g,
                                        thumb_out=thumb_g,
                                        prev_frame=last_gui_frame,
                                        frame_out=frame_g,
                                        roi_diff_out=roi_diff_g,
                                        roi_stats_out=roi_stats_g,
                                        overlay_ms_out=ov_ms_g,
                                        raw_bytes_out=raw_bytes_g,
                                        grid_bytes_out=grid_bytes_g,
                                        stitch_bytes_out=stitch_bytes_g,
                                    ),
                                    timeout=cap_gui,
                                )
                            except asyncio.TimeoutError:
                                tool_text, data_url = f"gui_desktop lỗi (rc=124): Quá thời gian chờ ({int(cap_gui)}s)", None
                            if data_url:
                                img_sig = raw_hash_g[0] if raw_hash_g else f"{len(data_url)}:{data_url[-64:]}"
                                if img_sig == last_gui_img_sig and is_action_g:
                                    await asyncio.sleep(0.6)
                                    settle_hash_g: list[str] = []
                                    settle_thumb_g: list[bytes] = []
                                    settle_frame_g: list[tuple[int, int, bytes]] = []
                                    settle_roi_g: list[float] = []
                                    settle_stats_g: list[tuple[float, float]] = []
                                    settle_ov_ms_g: list[float] = []
                                    settle_raw_g: list[bytes] | None = [] if gui_trace_dir else None
                                    settle_grid_g: list[bytes] | None = [] if gui_trace_dir else None
                                    try:
                                        _, settle_url = await asyncio.wait_for(
                                            self._run_gui_desktop(
                                                environment,
                                                {"action": "screenshot", "take_screenshot": True},
                                                click_xy=cur_gui_xy or last_gui_click_xy,
                                                raw_hash_out=settle_hash_g,
                                                thumb_out=settle_thumb_g,
                                                prev_frame=last_gui_frame,
                                                frame_out=settle_frame_g,
                                                roi_diff_out=settle_roi_g,
                                                roi_stats_out=settle_stats_g,
                                                overlay_ms_out=settle_ov_ms_g,
                                                raw_bytes_out=settle_raw_g,
                                                grid_bytes_out=settle_grid_g,
                                            ),
                                            timeout=10.0,
                                        )
                                        if settle_url:
                                            data_url = settle_url
                                            img_sig = settle_hash_g[0] if settle_hash_g else f"{len(data_url)}:{data_url[-64:]}"
                                            if settle_thumb_g:
                                                thumb_g = settle_thumb_g
                                            if settle_frame_g:
                                                frame_g = settle_frame_g
                                            if settle_roi_g:
                                                roi_diff_g = settle_roi_g
                                            if settle_stats_g:
                                                roi_stats_g = settle_stats_g
                                            if settle_ov_ms_g:
                                                ov_ms_g = settle_ov_ms_g
                                            if settle_raw_g:
                                                raw_bytes_g = settle_raw_g
                                            if settle_grid_g:
                                                grid_bytes_g = settle_grid_g
                                    except asyncio.TimeoutError:
                                        pass
                                cur_thumb_g = thumb_g[-1] if thumb_g else None
                                seq_g_eff = _strip_redundant_screenshots(seq_g, bool(args.get("take_screenshot", True)))
                                act_kind_g = _gui_action_kind(seq_g_eff)
                                is_stitch_g = act_kind_g == "scroll_stitch" or tool_text.startswith("scroll_stitch OK")
                                roi_pct_g = roi_stats_g[-1][0] if roi_stats_g else (roi_diff_g[-1] if roi_diff_g else None)
                                roi_l1_g = roi_stats_g[-1][1] if roi_stats_g else None
                                metrics_g = compute_screen_metrics(
                                    last_gui_thumb,
                                    cur_thumb_g,
                                    thumb_history=gui_thumb_history,
                                    roi_diff_pct=roi_pct_g,
                                    roi_l1=roi_l1_g,
                                    roi_changed_frac_full=(round(roi_pct_g / 100.0, 4) if roi_pct_g is not None else None),
                                    roi_l1_full=roi_l1_g,
                                    action_kind=act_kind_g,
                                )
                                if is_stitch_g:
                                    change_kind_g, change_reason_g = "scroll_stitch", "stitched_frames"
                                else:
                                    change_kind_g, change_reason_g = classify_screen_change(
                                        metrics_g,
                                        action_kind=act_kind_g,
                                        struct_changed=False,
                                        is_action=is_action_g,
                                        raw_same=(img_sig == last_gui_img_sig),
                                    )
                                if is_action_g and change_kind_g == "local_ui":
                                    progress_epoch += 1
                                    last_progress_step = step_idx
                                diff_pct_g = metrics_g.get("diff_pct")
                                if diff_pct_g is None and last_gui_thumb is not None and cur_thumb_g is not None:
                                    diff_pct_g = compute_frame_diff_pct(last_gui_thumb, cur_thumb_g)
                                state_pair_g, status_g, is_noop_g = _note_gui_screen(
                                    "gui_desktop", step_idx, args, img_sig, last_gui_img_sig, is_action_g,
                                )
                                if is_noop_g and "unproductive_loop" in status_g:
                                    change_kind_g = "unproductive_loop"
                                    change_reason_g = status_g
                                is_stall_g = bool(is_action_g and not is_stitch_g and change_kind_g in ("none", "micro_visual", "unproductive_loop"))
                                diff_note_g = f", {change_kind_g} ({change_reason_g})" if is_action_g else ""
                                if diff_pct_g is not None:
                                    diff_note_g += f", diff={diff_pct_g:.1f}%"
                                if roi_pct_g is not None and diff_pct_g is not None and diff_pct_g < 2.0:
                                    diff_note_g += f", roi={roi_pct_g:.2f}%"
                                tool_text += f"\n[MÀN HÌNH: {state_pair_g} ({status_g}{diff_note_g})]"
                                if is_noop_g:
                                    tool_text += " — KHÔNG lặp lại thao tác/tọa độ này."
                                    if "unproductive_loop" in status_g and not unproductive_hint_sent:
                                        unproductive_hint_sent = True
                                        tool_text += "\n(Gợi ý thoát lặp: gọi `pin_fact(key='gui_state', fact='Đã kiểm tra: [mã phiếu/dòng -> trạng thái/tọa độ]')` để nhớ vị trí đã duyệt thay vì click vòng tròn qua lại giữa các hàng.)"
                                cur_sid_g = screen_id_map.get(img_sig, "")
                                if "unproductive_loop" in status_g or "không lưu được" in (tool_text or "").lower():
                                    gui_in_error_or_loop = True
                                elif change_kind_g in ("local_ui", "structural", "scroll_moved"):
                                    gui_in_error_or_loop = False
                                if _is_gui_mutating_seq(seq_g_eff):
                                    if not gui_mutated_since_verify:
                                        gui_verify_epoch += 1
                                        gui_verify_blocked_epoch = -1
                                        gui_verify_blocked_once = False
                                    gui_mutated_since_verify = True
                                    if not is_noop_g:
                                        gui_action_mutates += 1
                                        if _gui_seq_is_submit_like(seq_g_eff, prev_had_type=(step_idx - last_type_step <= 2)) or change_kind_g == "local_ui":
                                            gui_submit_like_count += 1
                                            last_gui_mutation_step = max(last_gui_mutation_step, step_idx)
                                elif (not is_action_g or _gui_seq_has_reload(seq_g_eff)) and gui_mutated_since_verify:
                                    gui_mutated_since_verify = False
                                    gui_verify_blocked_epoch = -1
                                    gui_verify_blocked_once = False
                                if any(str(a.get("type") or a.get("action") or "").strip().lower() == "type" for a in seq_g_eff):
                                    last_type_step = step_idx
                                    last_type_submitted = _gui_seq_is_submit_like(seq_g_eff, prev_had_type=False)
                                elif (
                                    last_type_step >= 0
                                    and step_idx - last_type_step <= 3
                                    and (_gui_seq_is_submit_like(seq_g_eff, prev_had_type=True) or _gui_seq_has_save(seq_g_eff))
                                ):
                                    last_type_submitted = True
                                if _gui_type_needs_clear_hint(seq_g_eff, prev_gui_had_clear_or_find):
                                    tool_text += "\n(Lưu ý: Nếu ô này có sẵn giá trị cũ, kiểm tra ảnh xem có bị gõ nối không (vd `CU_MOI`) — nếu có hãy `triple_click` hoặc `ctrl+a` rồi gõ lại.)"
                                prev_gui_had_clear_or_find = _gui_seq_ends_with_clear_or_find(seq_g_eff)
                                if _gui_seq_has_save(seq_g_eff) and (cur_sid_g in pdf_screen_sids or not policy_pinned):
                                    tool_text += "\n(Nhắc PDF: PDF đã hiển thị trên trình duyệt thì đọc trực tiếp trên màn hình, KHÔNG tải/lưu file. Nếu đang mở nhầm hộp thoại Save File, nhấn `Escape` ngay.)"
                                if (
                                    policy_pinned
                                    and cur_sid_g in pdf_screen_sids
                                    and step_idx > last_progress_step
                                    and step_idx - last_pdf_remind_step >= 3
                                ):
                                    last_pdf_remind_step = step_idx
                                    tool_text += "\n(Nhắc: quy chế PDF đã ghim ở `key='policy'` — quay lại danh sách và xử lý mục `[ ]` tiếp theo trong `key='plan'`.)"
                                _save_gui_trace(
                                    gui_trace_dir,
                                    step=traj.next_step_id(),
                                    surface="gui_desktop",
                                    actions=seq_g_eff,
                                    change_kind=change_kind_g,
                                    reason=change_reason_g,
                                    overlay_ms=ov_ms_g[-1] if ov_ms_g else None,
                                    struct_info=None,
                                    metrics=metrics_g,
                                    raw_sha=img_sig,
                                    note=f"{state_pair_g} ({status_g})",
                                    raw_png_bytes=raw_bytes_g[-1] if raw_bytes_g else None,
                                    grid_png_bytes=grid_bytes_g[-1] if grid_bytes_g else None,
                                    stitch_png_bytes=stitch_bytes_g[-1] if stitch_bytes_g else None,
                                )
                                pending_images.append((f"gui_desktop_screenshot [b{step_idx}, {state_pair_g}]", data_url))
                                saw_image_next = True
                                consecutive_errors = 0
                                img_changed_g = img_sig not in recent_gui_img_sigs
                                nav_only_g = all(_is_gui_nav_action(a) for a in seq_g)
                                last_gui_nav_only = bool(is_action_g and img_changed_g and nav_only_g and not is_stall_g)
                                last_gui_simple_exec = bool(
                                    is_action_g
                                    and img_changed_g
                                    and not is_stall_g
                                    and change_kind_g in ("structural", "scroll_moved", "local_ui")
                                    and (len(seq_g) >= 2 or act_kind_g in ("type", "key", "scroll"))
                                )
                                if is_action_g and (img_sig == last_gui_img_sig or (img_sig in recent_gui_img_sigs and call_sig == last_gui_sig)):
                                    unchanged_img_count += 1
                                    gui_stuck_count += 1
                                    micro_diff_streak = 0
                                    if gui_stuck_count >= 2:
                                        tool_text += "\nCẢNH BÁO: Màn hình KHÔNG ĐỔI hoặc lặp lại ảnh cũ sau thao tác GUI — hãy dùng `PageDown`/`End`/`Ctrl+F` hoặc đổi vị trí thao tác."
                                        escalate_next = True
                                elif is_stall_g:
                                    unchanged_img_count = 0
                                    micro_diff_streak += 1
                                    if micro_diff_streak >= 2:
                                        gui_stuck_count += 1
                                        escalate_next = True
                                        if change_kind_g == "none":
                                            tool_text += "\n(Gợi ý khi màn hình đứng yên 2 lần: kiểm tra lại dấu cộng đỏ so với nút thật, nhấn `Escape` nếu vướng hộp thoại Save File/modal, hoặc dùng thanh địa chỉ URL / ô lọc của trang.)"
                                        hint_g = match_runtime_skill_hint(
                                            is_gui=True,
                                            diff_pct=diff_pct_g,
                                            micro_diff_streak=micro_diff_streak,
                                            has_gui_api=True,
                                        )
                                        if hint_g:
                                            tool_text += f"\n{hint_g}"
                                else:
                                    unchanged_img_count = 0
                                    gui_stuck_count = 0
                                    micro_diff_streak = 0
                                if consec_single_scroll >= 2:
                                    tool_text += "\nGỢI Ý: Đã cuộn đơn lẻ nhiều bước — hãy gộp `actions=[...]` hoặc dùng phím `PageDown`/`End`/`Ctrl+F` để nhanh hơn."
                                recent_gui_img_sigs.append(img_sig)
                                if len(recent_gui_img_sigs) > 4:
                                    recent_gui_img_sigs.pop(0)
                                recent_gui_states.append((last_gui_img_sig or img_sig, call_sig[:40], cur_gui_xy))
                                if len(recent_gui_states) > 12:
                                    recent_gui_states.pop(0)
                                if cur_gui_xy is not None:
                                    last_gui_click_xy = cur_gui_xy
                                if cur_thumb_g is not None:
                                    last_gui_thumb = cur_thumb_g
                                    gui_thumb_history.append(cur_thumb_g)
                                    if len(gui_thumb_history) > HISTORY_MAX:
                                        gui_thumb_history.pop(0)
                                if frame_g:
                                    last_gui_frame = frame_g[-1]
                                last_gui_diff_pct = diff_pct_g
                                last_gui_sig, last_gui_img_sig = call_sig, img_sig
                            elif not need_shot_g and not tool_text.startswith("gui_desktop lỗi"):
                                entry_g = ws_index.record_gui_click(step_idx, args, outcome="OK (không chụp)")
                                if entry_g:
                                    ws_index.record_action(step_idx, f"gui_desktop {entry_g.split(':', 1)[-1]}")
                                else:
                                    ws_index.record_action(step_idx, "gui_desktop OK (không chụp)")
                                consecutive_errors = 0
                                if cur_gui_xy is not None:
                                    last_gui_click_xy = cur_gui_xy
                            else:
                                ws_index.record_gui_click(step_idx, args, outcome="ERR")
                                ws_index.record_action(step_idx, f"gui_desktop ERR: {_result_gist(tool_text, 40)}")
                                consecutive_errors += 1

                    elif fn_name == "x11_gui":
                        if surf_probed and not has_x11:
                            tool_text = (
                                "KHÔNG CÓ `x11_gui` trong container này (biến môi trường `DISPLAY` trống khi dò đầu bài). "
                                "Đừng gọi lại `x11_gui` — hãy dùng `exec_python` / `run_bash` / HTTP API (`vnpt_kit.HttpSession`)."
                            )
                            ws_index.record_action(step_idx, "x11_gui blocked (no DISPLAY)")
                            consecutive_errors += 1
                            noise_this = True
                            traj_obs.append({"content": tool_text})
                            messages.append({"role": "tool", "tool_call_id": tc.id, "content": tool_text})
                            noise_indices.add(len(messages) - 1)
                            continue
                        args = self._normalize_gui_args(args)
                        cur_xy = _extract_last_click_xy(args)
                        same_state_hits_x = 0
                        pingpong_hits_x = 0
                        if cur_xy is not None:
                            for st_img, _, st_xy in recent_gui_states[-10:]:
                                if (
                                    st_xy is not None
                                    and abs(cur_xy[0] - st_xy[0]) <= 15
                                    and abs(cur_xy[1] - st_xy[1]) <= 15
                                ):
                                    pingpong_hits_x += 1
                                    if last_gui_img_sig is not None and st_img == last_gui_img_sig:
                                        same_state_hits_x += 1
                        row_band_hits_x = _count_gui_row_band_hits(cur_xy, recent_gui_states)
                        if (
                            same_state_hits_x >= 2
                            or pingpong_hits_x >= 4
                            or row_band_hits_x >= 4
                            or (
                                cur_xy is not None
                                and last_click_xy is not None
                                and unchanged_img_count >= 3
                                and abs(cur_xy[0] - last_click_xy[0]) <= 15
                                and abs(cur_xy[1] - last_click_xy[1]) <= 15
                            )
                        ):
                            if row_band_hits_x >= 4 and same_state_hits_x < 2 and pingpong_hits_x < 4:
                                tool_text = (
                                    f"CHẶN LẶP DÒNG X11 `y≈{cur_xy[1]}` ({row_band_hits_x}/6 lượt gần nhất trượt ngang quanh cùng dòng ±10px). "
                                    "Không đổi `x` mò trên dòng này nữa — dùng `Ctrl+F`, `Tab`+`Enter`, `PageDown` hoặc kiểm tra lại tọa độ `y` thật."
                                )
                            else:
                                tool_text = (
                                    f"CHẶN CLICK LẶP X11: ảnh không đổi hoặc lặp qua lại quanh {cur_xy or last_click_xy} (±15px, lặp={max(same_state_hits_x, pingpong_hits_x, unchanged_img_count)}). "
                                    "Hãy dùng phím mũi tên/PageDown/Tab/Enter, cuộn, hoặc kiểm tra cửa sổ đang active (`xdotool getactivewindow`)."
                                )
                            ws_index.record_gui_click(step_idx, args, outcome="CHẶN LẶP", is_noop_or_loop=True)
                            ws_index.record_action(step_idx, f"x11_gui blocked repeat {cur_xy or last_click_xy}")
                            escalate_next = True
                            pro_cooldown = 3
                            consecutive_errors += 1
                            traj_obs.append({"content": tool_text})
                            messages.append({"role": "tool", "tool_call_id": tc.id, "content": tool_text})
                            continue
                        raw_actions_x = args.get("actions")
                        if isinstance(raw_actions_x, list) and len(raw_actions_x) > 12:
                            args = {**args, "actions": raw_actions_x[:12]}
                            raw_actions_x = args["actions"]
                        seq_x = _parse_actions_arg(raw_actions_x) or [args]
                        if _should_soft_block_reload(
                            seq_x,
                            step_idx=step_idx,
                            last_type_step=last_type_step,
                            reload_warned_for_type=reload_warned_for_type,
                            last_type_submitted=last_type_submitted,
                            gui_mutated_since_verify=gui_mutated_since_verify,
                            in_error_or_loop=gui_in_error_or_loop,
                        ):
                            reload_warned_for_type = last_type_step
                            tool_text = (
                                "Vừa nhập form — bấm `ctrl+r`/`f5` sẽ mất nội dung chưa lưu. "
                                "Xác nhận gửi/lưu trước, hoặc gọi lại nếu thực sự muốn tải lại."
                            )
                            ws_index.record_action(step_idx, "x11_gui reload soft-blocked after type")
                            consecutive_errors = 0
                            traj_obs.append({"content": tool_text})
                            messages.append({"role": "tool", "tool_call_id": tc.id, "content": tool_text})
                            continue
                        need_shot_x = bool(args.get("take_screenshot", True)) or any(
                            str(a.get("action") or a.get("type") or "") == "screenshot" for a in seq_x
                        )
                        rem_x11 = max(5.0, TASK_SOFT_BUDGET_SEC - (time.monotonic() - t0))
                        cap_x11 = min(15.0 if finalize_mode else 30.0, rem_x11)
                        raw_hash_x: list[str] = []
                        thumb_x: list[bytes] = []
                        frame_x: list[tuple[int, int, bytes]] = []
                        roi_diff_x: list[float] = []
                        roi_stats_x: list[tuple[float, float]] = []
                        struct_info_x: list[dict[str, str]] = []
                        ov_ms_x: list[float] = []
                        raw_bytes_x: list[bytes] | None = [] if gui_trace_dir else None
                        grid_bytes_x: list[bytes] | None = [] if gui_trace_dir else None
                        stitch_bytes_x: list[bytes] | None = [] if gui_trace_dir else None
                        try:
                            tool_text, data_url = await asyncio.wait_for(
                                self._run_x11_gui(
                                    environment,
                                    args,
                                    display=x11_display,
                                    click_xy=cur_xy or last_click_xy,
                                    raw_hash_out=raw_hash_x,
                                    thumb_out=thumb_x,
                                    prev_frame=last_gui_frame,
                                    frame_out=frame_x,
                                    roi_diff_out=roi_diff_x,
                                    roi_stats_out=roi_stats_x,
                                    struct_info_out=struct_info_x,
                                    overlay_ms_out=ov_ms_x,
                                    raw_bytes_out=raw_bytes_x,
                                    grid_bytes_out=grid_bytes_x,
                                    stitch_bytes_out=stitch_bytes_x,
                                ),
                                timeout=cap_x11,
                            )
                        except asyncio.TimeoutError:
                            tool_text, data_url = f"x11_gui lỗi (rc=124): Quá thời gian chờ ({int(cap_x11)}s)", None
                        if data_url:
                            is_action = bool(args.get("actions")) or str(args.get("action") or args.get("type") or "screenshot").strip().lower() != "screenshot"
                            img_sig = raw_hash_x[0] if raw_hash_x else f"{len(data_url)}:{data_url[-64:]}"
                            if img_sig == last_gui_img_sig and is_action:
                                await asyncio.sleep(0.6)
                                settle_hash_x: list[str] = []
                                settle_thumb_x: list[bytes] = []
                                settle_frame_x: list[tuple[int, int, bytes]] = []
                                settle_roi_x: list[float] = []
                                settle_stats_x: list[tuple[float, float]] = []
                                settle_struct_x: list[dict[str, str]] = []
                                settle_ov_ms_x: list[float] = []
                                settle_raw_x: list[bytes] | None = [] if gui_trace_dir else None
                                settle_grid_x: list[bytes] | None = [] if gui_trace_dir else None
                                try:
                                    _, settle_url = await asyncio.wait_for(
                                        self._run_x11_gui(
                                            environment,
                                            {"action": "screenshot"},
                                            display=x11_display,
                                            click_xy=cur_xy or last_click_xy,
                                            raw_hash_out=settle_hash_x,
                                            thumb_out=settle_thumb_x,
                                            prev_frame=last_gui_frame,
                                            frame_out=settle_frame_x,
                                            roi_diff_out=settle_roi_x,
                                            roi_stats_out=settle_stats_x,
                                            struct_info_out=settle_struct_x,
                                            overlay_ms_out=settle_ov_ms_x,
                                            raw_bytes_out=settle_raw_x,
                                            grid_bytes_out=settle_grid_x,
                                        ),
                                        timeout=10.0,
                                    )
                                    if settle_url:
                                        data_url = settle_url
                                        img_sig = settle_hash_x[0] if settle_hash_x else f"{len(data_url)}:{data_url[-64:]}"
                                        if settle_thumb_x:
                                            thumb_x = settle_thumb_x
                                        if settle_frame_x:
                                            frame_x = settle_frame_x
                                        if settle_roi_x:
                                            roi_diff_x = settle_roi_x
                                        if settle_stats_x:
                                            roi_stats_x = settle_stats_x
                                        if settle_struct_x:
                                            struct_info_x = settle_struct_x
                                        if settle_ov_ms_x:
                                            ov_ms_x = settle_ov_ms_x
                                        if settle_raw_x:
                                            raw_bytes_x = settle_raw_x
                                        if settle_grid_x:
                                            grid_bytes_x = settle_grid_x
                                except asyncio.TimeoutError:
                                    pass
                            cur_thumb_x = thumb_x[-1] if thumb_x else None
                            cur_struct_x = struct_info_x[-1] if struct_info_x else None
                            struct_changed_x = bool(last_x11_struct and cur_struct_x and cur_struct_x != last_x11_struct)
                            seq_x_eff = _strip_redundant_screenshots(seq_x, bool(args.get("take_screenshot", True)))
                            act_kind_x = _gui_action_kind(seq_x_eff)
                            is_stitch_x = act_kind_x == "scroll_stitch" or tool_text.startswith("scroll_stitch OK")
                            roi_pct_x = roi_stats_x[-1][0] if roi_stats_x else (roi_diff_x[-1] if roi_diff_x else None)
                            roi_l1_x = roi_stats_x[-1][1] if roi_stats_x else None
                            metrics_x = compute_screen_metrics(
                                last_gui_thumb,
                                cur_thumb_x,
                                thumb_history=gui_thumb_history,
                                roi_diff_pct=roi_pct_x,
                                roi_l1=roi_l1_x,
                                roi_changed_frac_full=(round(roi_pct_x / 100.0, 4) if roi_pct_x is not None else None),
                                roi_l1_full=roi_l1_x,
                                action_kind=act_kind_x,
                            )
                            if is_stitch_x:
                                change_kind_x, change_reason_x = "scroll_stitch", "stitched_frames"
                            else:
                                change_kind_x, change_reason_x = classify_screen_change(
                                    metrics_x,
                                    action_kind=act_kind_x,
                                    struct_changed=struct_changed_x,
                                    is_action=is_action,
                                    raw_same=(img_sig == last_gui_img_sig),
                                )
                            if is_action and change_kind_x == "local_ui":
                                progress_epoch += 1
                                last_progress_step = step_idx
                            diff_pct_x = metrics_x.get("diff_pct")
                            if diff_pct_x is None and last_gui_thumb is not None and cur_thumb_x is not None:
                                diff_pct_x = compute_frame_diff_pct(last_gui_thumb, cur_thumb_x)
                            state_pair_x, status_x, is_noop_x = _note_gui_screen(
                                "x11_gui", step_idx, args, img_sig, last_gui_img_sig, is_action,
                            )
                            if is_noop_x and "unproductive_loop" in status_x:
                                change_kind_x = "unproductive_loop"
                                change_reason_x = status_x
                            is_stall_x = bool(is_action and not is_stitch_x and change_kind_x in ("none", "micro_visual", "unproductive_loop"))
                            diff_note_x = f", {change_kind_x} ({change_reason_x})" if is_action else ""
                            if diff_pct_x is not None:
                                diff_note_x += f", diff={diff_pct_x:.1f}%"
                            if roi_pct_x is not None and diff_pct_x is not None and diff_pct_x < 2.0:
                                diff_note_x += f", roi={roi_pct_x:.2f}%"
                            tool_text += f"\n[MÀN HÌNH: {state_pair_x} ({status_x}{diff_note_x})]"
                            if is_noop_x:
                                tool_text += " — KHÔNG lặp lại thao tác/tọa độ/phím này."
                                if "unproductive_loop" in status_x and not unproductive_hint_sent:
                                    unproductive_hint_sent = True
                                    tool_text += "\n(Gợi ý thoát lặp: gọi `pin_fact(key='gui_state', fact='Đã kiểm tra: [mã phiếu/dòng -> trạng thái/tọa độ]')` để nhớ vị trí đã duyệt thay vì click vòng tròn qua lại giữa các hàng.)"
                            if "unproductive_loop" in status_x or "không lưu được" in (tool_text or "").lower():
                                gui_in_error_or_loop = True
                            elif change_kind_x in ("local_ui", "structural", "scroll_moved"):
                                gui_in_error_or_loop = False
                            if _is_gui_mutating_seq(seq_x_eff):
                                if not gui_mutated_since_verify:
                                    gui_verify_epoch += 1
                                    gui_verify_blocked_epoch = -1
                                    gui_verify_blocked_once = False
                                gui_mutated_since_verify = True
                                if not is_noop_x:
                                    gui_action_mutates += 1
                                    if _gui_seq_is_submit_like(seq_x_eff, prev_had_type=(step_idx - last_type_step <= 2)) or change_kind_x == "local_ui":
                                        gui_submit_like_count += 1
                                        last_gui_mutation_step = max(last_gui_mutation_step, step_idx)
                            elif (not is_action or _gui_seq_has_reload(seq_x_eff)) and gui_mutated_since_verify:
                                gui_mutated_since_verify = False
                                gui_verify_blocked_epoch = -1
                                gui_verify_blocked_once = False
                            if any(str(a.get("type") or a.get("action") or "").strip().lower() == "type" for a in seq_x_eff):
                                last_type_step = step_idx
                                last_type_submitted = _gui_seq_is_submit_like(seq_x_eff, prev_had_type=False)
                            elif (
                                last_type_step >= 0
                                and step_idx - last_type_step <= 3
                                and (_gui_seq_is_submit_like(seq_x_eff, prev_had_type=True) or _gui_seq_has_save(seq_x_eff))
                            ):
                                last_type_submitted = True
                            if _gui_type_needs_clear_hint(seq_x_eff, prev_gui_had_clear_or_find):
                                tool_text += "\n(Lưu ý: Nếu ô này có sẵn giá trị cũ, kiểm tra ảnh xem có bị gõ nối không (vd `CU_MOI`) — nếu có hãy `triple_click` hoặc `ctrl+a` rồi gõ lại.)"
                            prev_gui_had_clear_or_find = _gui_seq_ends_with_clear_or_find(seq_x_eff)
                            if _gui_seq_has_save(seq_x_eff) and not policy_pinned:
                                tool_text += "\n(Nhắc PDF: PDF đã hiển thị trên trình duyệt thì đọc trực tiếp trên màn hình, KHÔNG tải/lưu file. Nếu đang mở nhầm hộp thoại Save File, nhấn `Escape` ngay.)"
                            _save_gui_trace(
                                gui_trace_dir,
                                step=traj.next_step_id(),
                                surface="x11_gui",
                                actions=seq_x_eff,
                                change_kind=change_kind_x,
                                reason=change_reason_x,
                                overlay_ms=ov_ms_x[-1] if ov_ms_x else None,
                                struct_info=cur_struct_x,
                                metrics=metrics_x,
                                raw_sha=img_sig,
                                note=f"{state_pair_x} ({status_x})",
                                raw_png_bytes=raw_bytes_x[-1] if raw_bytes_x else None,
                                grid_png_bytes=grid_bytes_x[-1] if grid_bytes_x else None,
                                stitch_png_bytes=stitch_bytes_x[-1] if stitch_bytes_x else None,
                            )
                            pending_images.append((f"x11_screenshot [b{step_idx}, {state_pair_x}]", data_url))
                            saw_image_next = True
                            consecutive_errors = 0
                            if is_action and img_sig == last_gui_img_sig:
                                unchanged_img_count += 1
                                micro_diff_streak = 0
                                if call_sig == last_gui_sig:
                                    gui_stuck_count += 1
                                if unchanged_img_count >= 2 or gui_stuck_count >= 2:
                                    tool_text += (
                                        f"\nCẢNH BÁO: Màn hình X11 KHÔNG ĐỔI qua {unchanged_img_count} thao tác liên tiếp "
                                        "(kể cả lệch tọa độ nhẹ). Hãy đổi sang cuộn, phím Tab/Enter/PageDown hoặc kiểm tra vùng click."
                                    )
                                    escalate_next = True
                            elif is_stall_x:
                                unchanged_img_count = 0
                                micro_diff_streak += 1
                                if micro_diff_streak >= 2:
                                    gui_stuck_count += 1
                                    escalate_next = True
                                    hint_x = match_runtime_skill_hint(
                                        is_gui=True,
                                        diff_pct=diff_pct_x,
                                        micro_diff_streak=micro_diff_streak,
                                        has_gui_api=False,
                                    )
                                    if hint_x:
                                        tool_text += f"\n{hint_x}"
                            else:
                                unchanged_img_count = 0
                                gui_stuck_count = 0
                                micro_diff_streak = 0
                            img_changed_x = img_sig not in recent_gui_img_sigs
                            nav_only_x = all(_is_gui_nav_action(a) for a in seq_x)
                            last_gui_nav_only = bool(is_action and img_changed_x and nav_only_x and not is_stall_x)
                            last_gui_simple_exec = bool(
                                is_action
                                and img_changed_x
                                and not is_stall_x
                                and change_kind_x in ("structural", "scroll_moved", "local_ui")
                                and (len(seq_x) >= 2 or act_kind_x in ("type", "key", "scroll"))
                            )
                            recent_gui_img_sigs.append(img_sig)
                            if len(recent_gui_img_sigs) > 4:
                                recent_gui_img_sigs.pop(0)
                            recent_gui_states.append((last_gui_img_sig or img_sig, call_sig[:40], cur_xy))
                            if len(recent_gui_states) > 12:
                                recent_gui_states.pop(0)
                            if cur_xy is not None:
                                last_click_xy = cur_xy
                            if cur_thumb_x is not None:
                                last_gui_thumb = cur_thumb_x
                                gui_thumb_history.append(cur_thumb_x)
                                if len(gui_thumb_history) > HISTORY_MAX:
                                    gui_thumb_history.pop(0)
                            if cur_struct_x:
                                last_x11_struct = cur_struct_x
                            if frame_x:
                                last_gui_frame = frame_x[-1]
                            last_gui_diff_pct = diff_pct_x
                            last_gui_sig, last_gui_img_sig = call_sig, img_sig
                        elif not need_shot_x and not tool_text.startswith("x11_gui lỗi"):
                            entry_x = ws_index.record_gui_click(step_idx, args, outcome="OK (không chụp)")
                            if entry_x:
                                ws_index.record_action(step_idx, f"x11_gui {entry_x.split(':', 1)[-1]}")
                            else:
                                ws_index.record_action(step_idx, "x11_gui OK (không chụp)")
                            consecutive_errors = 0
                            if cur_xy is not None:
                                last_click_xy = cur_xy
                        else:
                            ws_index.record_gui_click(step_idx, args, outcome="ERR")
                            ws_index.record_action(step_idx, f"x11_gui ERR: {_result_gist(tool_text, 40)}")
                            consecutive_errors += 1

                    elif fn_name == "run_parallel":
                        raw_cmds = args.get("commands")
                        cmds_list = [str(c) for c in raw_cmds if str(c).strip()] if isinstance(raw_cmds, list) else []
                        if not cmds_list:
                            tool_text = "Lỗi `run_parallel`: cần danh sách `commands` không rỗng."
                            consecutive_errors += 1
                            noise_this = True
                        else:
                            remaining_p = TASK_SOFT_BUDGET_SEC - (time.monotonic() - t0)
                            cap_p = 15 if finalize_mode else 60
                            tsec_p = _cap_timeout(args.get("timeout_sec"), remaining_p, default=min(45, cap_p), hard_cap=cap_p)
                            ov_box = [cmd_counter]
                            tool_text = await self._run_parallel(
                                environment,
                                cmds_list,
                                tsec_p,
                                step_idx=step_idx,
                                ws_index=ws_index,
                                failed_pdf_paths=failed_pdf_paths,
                                global_pdf_tripped=global_pdf_tripped,
                                completed_mutation_fps=completed_mutation_fps,
                                uncertain_mutation_fps=uncertain_mutation_fps,
                                overflow_counter=ov_box,
                            )
                            cmd_counter = ov_box[0]
                            consecutive_errors = 0

                    elif fn_name == "start_job":
                        jcmd = str(args.get("command") or "")
                        jlabel = str(args.get("label") or "")
                        jmem = max(64, _safe_int(args.get("mem_mb_est"), 256))
                        blk_j, _ = _check_bash_guards(
                            jcmd, failed_pdf_paths, global_pdf_tripped, completed_mutation_fps, uncertain_mutation_fps,
                        )
                        if blk_j:
                            tool_text = blk_j
                            consecutive_errors += 1
                            noise_this = True
                        else:
                            job_counter += 1
                            ok_j, tool_text, jid_new = await self._start_bg_job(
                                environment, bg_jobs, job_counter, jcmd, jlabel, jmem,
                            )
                            if ok_j:
                                ws_index.record_action(step_idx, f"start_job {jid_new} ({jlabel or jcmd[:24]}) => running")
                                consecutive_errors = 0
                            else:
                                consecutive_errors += 1
                                noise_this = True

                    elif fn_name == "check_jobs":
                        if not bg_jobs:
                            tool_text = "Không có tác vụ nền nào."
                        else:
                            done_now = await self._poll_bg_jobs(environment, bg_jobs, tail_lines=20)
                            for ev in done_now:
                                ev["done_step"] = step_idx
                            lines_j: list[str] = []
                            for j in bg_jobs.values():
                                st = j["status"]
                                dur = j.get("duration_s") if st == "done" else (time.monotonic() - j["started_at"])
                                hdr = f"- {j['id']} ({j['label'] or 'job'}) status={st} rc={j.get('rc')} t={dur:.1f}s log={j['out_path']}"
                                if st == "running":
                                    _, tail_r, _ = await self._exec(
                                        environment,
                                        f"tail -n 15 {shlex.quote(j['out_path'])} 2>/dev/null || true",
                                        timeout_sec=5,
                                    )
                                    tail_s = (tail_r or "").strip()
                                    if tail_s:
                                        hdr += f"\n  {tail_s[:600]}"
                                elif j.get("tail"):
                                    hdr += f"\n  {str(j['tail'])[-600:]}"
                                lines_j.append(hdr)
                            tool_text = "TRẠNG THÁI TÁC VỤ NỀN:\n" + "\n".join(lines_j)
                        consecutive_errors = 0
                        ws_index.record_action(step_idx, f"check_jobs ({len(bg_jobs)} jobs)")

                    elif fn_name == "kill_job":
                        target_id = str(args.get("job_id") or "").strip()
                        jinfo = bg_jobs.get(target_id)
                        if not jinfo:
                            tool_text = f"Không tìm thấy tác vụ nền `{target_id}`."
                            consecutive_errors += 1
                            noise_this = True
                        elif jinfo["status"] != "running":
                            tool_text = f"Tác vụ `{target_id}` đã ở trạng thái `{jinfo['status']}`."
                            consecutive_errors = 0
                        else:
                            jpid = str(jinfo.get("pid") or "")
                            if jpid.isdigit():
                                await self._exec(
                                    environment,
                                    f"kill -TERM -{jpid} 2>/dev/null || kill -TERM {jpid} 2>/dev/null || true",
                                    timeout_sec=8,
                                )
                            jinfo["status"] = "killed"
                            tool_text = f"Đã dừng tác vụ nền `{target_id}` (pid={jpid})."
                            consecutive_errors = 0
                            ws_index.record_action(step_idx, f"kill_job {target_id} => killed")

                    elif fn_name == "finish":
                        summary = str(args.get("summary", ""))
                        remaining = TASK_SOFT_BUDGET_SEC - (time.monotonic() - t0)
                        pinned_txt = "\n".join(
                            str(messages[pi].get("content") or "")
                            for pi in sorted(pinned_key_to_idx.values())
                            if pi < len(messages)
                        )
                        if (
                            is_batch_gui_task
                            and not finish_plan_warned
                            and (time.monotonic() - t0) < 470.0
                            and "plan" in pinned_key_to_idx
                            and "[ ]" in str(messages[pinned_key_to_idx["plan"]].get("content") or "")
                        ):
                            finish_plan_warned = True
                            tool_text = (
                                "NHẮC TRƯỚC KHI `finish`: Trong `key='plan'` vẫn còn mục `[ ]` chưa hoàn thành. "
                                "Hãy kiểm tra lại danh sách thật trên app xem đã xử lý xong hết chưa, cập nhật `[x]` và `answer.json`, rồi gọi `finish` lại."
                            )
                            ws_index.record_action(step_idx, "finish soft-warned unfinished [ ] in plan")
                            consecutive_errors = 0
                            traj_obs.append({"content": tool_text})
                            messages.append({"role": "tool", "tool_call_id": tc.id, "content": tool_text})
                            continue
                        surf_lbl = detect_surface_type(
                            f"{'gui_api ' if has_gui_api else ''}{'x11 ' if has_x11 else ''}{' '.join(probe_hosts)}",
                            instruction,
                        )
                        self._last_rt_tokens = (0, 0)
                        self._last_rt_note = ""
                        accepted, tool_text, bounced_pro, finish_audit_bounces = await self._check_finish(
                            environment,
                            initial_hashes,
                            expected_outputs,
                            bg_jobs,
                            summary=summary,
                            finalize_mode=finalize_mode,
                            active_model=active_model,
                            pro_model=models["pro"],
                            step_idx=step_idx,
                            remaining_sec=remaining,
                            finish_audit_bounces=finish_audit_bounces,
                            client=client,
                            instruction=instruction,
                            surface_type=surf_lbl,
                            pinned_facts=pinned_txt,
                            has_mutations=bool(ws_index.mutations),
                            task_tokens=total_in + total_out,
                            soft_out_rejects=soft_out_rejects,
                            last_mutation_step=_extract_last_mutation_step(ws_index, last_gui_mutation_step),
                            last_answer_write_step=last_answer_write_step,
                            stale_answer_warned_for_mut=stale_answer_warned_for_mut,
                        )
                        soft_out_rejects = int(getattr(self, "_last_soft_out_rejects", soft_out_rejects))
                        stale_answer_warned_for_mut = int(
                            getattr(self, "_last_stale_answer_warned_for_mut", stale_answer_warned_for_mut)
                        )
                        rt_pt, rt_ct = self._last_rt_tokens
                        total_in += rt_pt
                        total_out += rt_ct
                        if self._last_rt_note:
                            traj.add_step(
                                source="system",
                                message=f"Red-team verifier ({rt_pt}+{rt_ct} tok): {self._last_rt_note[:300]}",
                            )
                        if accepted:
                            ws_index.record_action(step_idx, "finish => ACCEPTED")
                            should_finish = True
                        else:
                            ws_index.record_action(
                                step_idx,
                                "finish => bounce v-pro review" if bounced_pro else f"finish => REJECTED ({_result_gist(tool_text, 36)})",
                            )
                            escalate_next = True
                            pro_cooldown = 2
                            force_medium_next = True
                    else:
                        tool_text = (
                            f"Công cụ `{fn_name}` không tồn tại. "
                            "Hãy dùng `exec_python`, `run_bash`, `read_file`, `extract_vision`, `write_file`, `edit_file`, `pin_fact` hoặc `finish`."
                        )
                        consecutive_errors += 1
                        noise_this = True

                    traj_obs.append({"content": _truncate(tool_text, 1200)})
                    transcript_buf.append(_format_transcript_entry(step_idx, fn_name, args, tool_text))
                    messages.append({"role": "tool", "tool_call_id": tc.id, "content": tool_text})
                    msg_idx = len(messages) - 1
                    if immutable_this:
                        immutable_indices.add(msg_idx)
                        if fn_name == "pin_fact":
                            pkey = str(args.get("key", "") or "").strip().lower()
                            if pkey:
                                pinned_key_to_idx[pkey] = msg_idx
                    elif pin_this:
                        pinned_indices.add(msg_idx)
                    elif noise_this:
                        noise_indices.add(msg_idx)

                traj.add_step(
                    source="agent",
                    model_name=active_model,
                    response_id=resp_id,
                    message=msg.content or "",
                    tool_calls=traj_tcs,
                    observations=traj_obs,
                    prompt_tokens=pt,
                    completion_tokens=ct,
                )

                # Update anti-greedy streak counters from executed tool calls
                _step_fns = [tc.get("function_name", "") for tc in traj_tcs]
                if len(_step_fns) == 1 and _step_fns[0] == "run_bash":
                    single_bash_streak += 1
                elif any(fn in ("exec_python", "run_parallel", "start_job") for fn in _step_fns):
                    single_bash_streak = 0
                if any(
                    fn == "pin_fact" and str((tc.get("arguments") or {}).get("key", "")).strip().lower() == "plan"
                    for fn, tc in zip(_step_fns, traj_tcs)
                ):
                    single_bash_streak = 0
                    single_gui_streak = 0
                _gui_tcs = [tc for fn, tc in zip(_step_fns, traj_tcs) if fn in ("gui_desktop", "x11_gui")]
                if _gui_tcs:
                    solo_non_gui_streak = 0
                    _g_args = _gui_tcs[0].get("arguments") or {}
                    _g_raw_acts = _parse_actions_arg(_g_args.get("actions"))
                    _g_acts = _strip_redundant_screenshots(
                        _g_raw_acts,
                        bool(_g_args.get("take_screenshot", True)),
                    ) if _g_raw_acts else None
                    _g_act_name = str(
                        (_g_acts[0].get("action") or _g_acts[0].get("type"))
                        if _g_acts and len(_g_acts) == 1
                        else (_g_args.get("action") or _g_args.get("type") or "")
                    ).strip().lower()
                    if len(_gui_tcs) == 1 and not (_g_acts and len(_g_acts) >= 2) and _g_act_name not in ("screenshot", "key"):
                        single_gui_streak += 1
                    else:
                        single_gui_streak = 0
                    if len(_gui_tcs) == 1 and len(_step_fns) == 1 and not (_g_acts and len(_g_acts) >= 2) and _g_act_name == "click":
                        single_gui_click_streak += 1
                    else:
                        single_gui_click_streak = 0
                    if all(_is_only_scroll_gui_call(tc.get("arguments") or {}) for tc in _gui_tcs):
                        only_scroll_streak += 1
                    else:
                        only_scroll_streak = 0
                else:
                    single_gui_click_streak = 0
                    only_scroll_streak = 0
                    if len(_step_fns) == 1 and _step_fns[0] in ("pin_fact", "view_image", "exec_python", "read_file", "write_file", "edit_file"):
                        solo_non_gui_streak += 1
                    else:
                        solo_non_gui_streak = 0
                    if any(fn in ("exec_python", "run_bash", "finish") for fn in _step_fns):
                        single_gui_streak = 0

                if pending_images:
                    img_parts: list[dict[str, Any]] = []
                    for label, data_url in pending_images:
                        img_parts.append({"type": "text", "text": f"Ảnh từ `{label}`:"})
                        img_parts.append({"type": "image_url", "image_url": {"url": data_url}})
                    messages.append({"role": "user", "content": img_parts})
                    last_turn_image_msgs = 1
                else:
                    last_turn_image_msgs = 0

                if transcript_buf and not should_finish:
                    chunk: list[str] = []
                    chunk_len = 0
                    batches: list[str] = []
                    for ln in transcript_buf:
                        if chunk and chunk_len + len(ln) + 1 > 32000:
                            batches.append("\n".join(chunk))
                            chunk = []
                            chunk_len = 0
                        chunk.append(ln)
                        chunk_len += len(ln) + 1
                    if chunk:
                        batches.append("\n".join(chunk))
                    for b_idx, payload in enumerate(batches):
                        prefix = "mkdir -p /tmp/work && " if b_idx == 0 else ""
                        await self._exec(
                            environment,
                            f"{prefix}printf '%s\\n' {shlex.quote(payload)} >> {TRANSCRIPT_PATH}",
                            timeout_sec=8,
                        )
                    transcript_buf.clear()

                if should_finish:
                    break
        finally:
            try:
                await self._cleanup_bg_jobs(environment, bg_jobs)
            except Exception:
                pass
            await client.close()
            context.n_input_tokens = total_in
            context.n_output_tokens = total_out
            traj.flush()

