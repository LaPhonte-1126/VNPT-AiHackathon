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
from collections import deque
import hashlib
import io
import inspect
import json
import os
import pathlib
import random
import re
import shlex
import shutil
import sys
import tarfile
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
    APITimeoutError,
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
    GUI_MAX_WAIT_SEC,
    GUI_PREFER_PRO,
    HTTP_READ_RE,
    JOB_DIR,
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
    TASK_DUMP_DEADLINE_SEC,
    TASK_CLEANUP_DEADLINE_SEC,
    TASK_SOFT_BUDGET_SEC,
    TRANSCRIPT_PATH,
    VNPT_KIT_PY,
    ActionLog,
    ContextBudget,
    ProgressTracker,
    StepLatencyTracker,
    _coord_int,
    _count_gui_row_band_hits,
    _update_single_gui_streak,
    _extract_key_tokens,
    _extract_last_click_xy,
    _gui_action_kind,
    _gui_seq_ends_with_clear_or_find,
    _gui_seq_has_reload,
    _gui_seq_has_save,
    _gui_seq_is_submit_like,
    _gui_type_needs_clear_hint,
    _is_gui_mutating_seq,
    is_gui_click_mutation_candidate,
    is_gui_submit_like,
    _is_only_scroll_gui_call,
    _normalize_keys_arg,
    _normalize_x11_key,
    _parse_actions_arg,
    _resolve_gui_trace_dir,
    _safe_float,
    _save_gui_trace,
    _should_soft_block_reload,
    _strip_redundant_screenshots,
    _count_effective_gui_actions,
    _batch_has_blind_select_submit,
    build_checklist_audit_summary,
    build_full_output_audit_py,
    check_exec_python_idempotency,
    coerce_gui_actions,
    compact_with_budget,
    count_2xx_writes,
    extract_error_signatures,
    extract_vision_batch,
    find_blocked_gui_key_hits,
    format_audit_for_verifier,
    format_budget_line as _rt_format_budget_line,
    is_output_path,
    is_uncertain_ocr,
    normalize_exec_obs_for_hash,
    parse_blocked_gui_keys,
    parse_output_report,
    record_recent_error_sigs,
    select_turn_decision,
    select_turn_model,
    WorkspaceIndex,
    _attach_index_block,
    _build_windowed_messages,
    _cap_timeout,
    _check_bash_guards,
    _check_python_guards,
    _check_py_syntax,
    _checkpoint_prompt,
    _compact_messages,  # backward-compat re-export; runtime uses compact_with_budget
    _copy_message_shallow,
    _error_hint,
    _estimate_chars,
    _extract_expected_outputs,
    _extract_pdf_paths,
    _format_env_probe,
    _format_transcript_entry,
    _head_tail,
    _is_protected_path,
    _is_soft_html_or_api_error,
    _is_truncated_v4,
    _pick_models,
    _result_gist,
    _safe_int,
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
from .helper.context_manager import prompt_role_chars
from .helper.guards import check_missing_python_imports
from .helper.skills import detect_runtime_skills
from .tools import TOOL_SCHEMAS, build_system_prompt
from .trajectory import TrajectoryWriter


def _exec_python_has_readback(code: str, stdout: str) -> bool:
    """Recognize a read-back that occurs after a successful API write in one script."""
    out_txt = str(stdout or "")
    if any(k in out_txt for k in ("Traceback", "status=4", "status=5")):
        return False
    # Strip full-line Python comments so commented examples do not falsely verify writes.
    active_lines = [ln for ln in str(code or "").splitlines() if not ln.lstrip().startswith("#")]
    text = "\n".join(active_lines)
    write_calls = list(re.finditer(r"\.(?:post|put|patch|delete)\s*\(", text, flags=re.I))
    write_calls.extend(re.finditer(r"urllib\.request\.urlopen\s*\(", text, flags=re.I))
    write_end = max((m.end() for m in write_calls), default=-1)
    if write_end >= 0 and re.search(r"\.get\s*\(|urllib\.request\.urlopen\s*\(", text[write_end:], flags=re.I):
        return True
    return bool(re.search(r"\b200\b[\s\S]*?read[-_ ]?back", out_txt, flags=re.I))


_WRITE_INTENT_RE = re.compile(
    r"\b(?:duyệt|từ chối|cập nhật|điều chỉnh|tạo\s+(?:phiếu|đơn|mới|lịch|tài khoản)|"
    r"nhập\s+kho|xuất\s+kho|hủy\s+đơn|đổi\s+đơn|gửi\s+(?:thư|email|mail|thông báo|yêu cầu)|"
    r"xếp\s+lịch|lập\s+lịch|chuyển\s+trạng\s+thái|ghi\s+nhận|xác\s+nhận|phê\s+duyệt|sửa\s+giá|đổi\s+giá|"
    r"approve|reject|update|create|delete|submit|cancel|reschedule)\b",
    re.IGNORECASE,
)

CONTAINER_PREINSTALL_SPECS: tuple[tuple[str, str], ...] = (
    ("requests", "requests"),
    ("openpyxl", "openpyxl"),
    ("pillow", "PIL"),
    ("beautifulsoup4", "bs4"),
    ("lxml", "lxml"),
    ("pypdf", "pypdf"),
    ("pdfplumber", "pdfplumber"),
    ("python-docx", "docx"),
    ("chardet", "chardet"),
    ("pyyaml", "yaml"),
    ("pandas", "pandas"),
)


def _select_turn_decision_with_escalate_cap(*args: Any, **kwargs: Any) -> tuple[str, bool, bool, str, str]:
    params = inspect.signature(select_turn_decision).parameters
    for name in ("escalate_turns_used", "escalate_turn_cap", "recent_error_count"):
        if name not in params:
            kwargs.pop(name, None)
    return select_turn_decision(*args, **kwargs)


def _is_verified_2xx_mutation(line: str) -> bool:
    try:
        record = json.loads(line)
    except (TypeError, ValueError):
        return False
    status = record.get("status") if isinstance(record, dict) else None
    return isinstance(status, int) and 200 <= status < 300 and record.get("ok") is not False


_NEGATED_WRITE_RE = re.compile(
    r"(?:\b(?:không|chưa|đừng|tránh|cấm|tuyệt đối không|chỉ\s+đọc|chỉ\s+tra\s+cứu|no|not|don'?t|never|without|read[- ]?only)\b(?:\s+\w+){0,4}\s*)$",
    re.IGNORECASE,
)


def _instruction_implies_system_write(instruction: str) -> bool:
    """True when the task instruction positively asks to mutate/submit/approve state (ignores negated mentions)."""
    txt = instruction or ""
    for m in _WRITE_INTENT_RE.finditer(txt):
        prefix = txt[max(0, m.start() - 48) : m.start()]
        if _NEGATED_WRITE_RE.search(prefix):
            continue
        return True
    return False


def _incomplete_plan_msg(plan_states: dict[str, dict[str, Any]] | None) -> str | None:
    """Describe actionable plans that still have pending or failed work."""
    if not plan_states:
        return None
    items = []
    for key, state in plan_states.items():
        actionable = int(state.get("actionable", 0) or 0)
        pending = int(state.get("pending", 0) or 0)
        failed = int(state.get("failed", 0) or 0)
        if actionable > 0 and (pending > 0 or failed > 0):
            ids = state.get("pending_ids") or []
            items.append(
                f"{key}: done_verified={int(state.get('done_verified', 0) or 0)}/{actionable}, "
                f"pending={pending}, failed={failed}, pending_ids={list(ids)}"
            )
    return (
        "Kế hoạch còn mục cần xử lý: " + "; ".join(items)
        + ". Hoàn tất hoặc cập nhật trạng thái; nếu ghi trực tiếp không dùng `apply_plan`, hãy xác minh read-back trước khi chốt."
        if items else None
    )


def _build_writes_stat_py(since_line: int) -> str:
    """Build container-side Python snippet summarizing /tmp/work/writes.jsonl without losing rows >20."""
    offset = max(0, int(since_line))
    return (
        "import json, os\n"
        "p='/tmp/work/writes.jsonl'\n"
        "if os.path.isfile(p):\n"
        "  ls=[l.rstrip('\\n') for l in open(p,'r',encoding='utf-8',errors='replace') if l.strip()]\n"
        "  print(f'TOTAL_LINES={len(ls)}')\n"
        f"  new_ls=ls[{offset}:]\n"
        "  ok2=0; errs=[]; oks=[]\n"
        "  for l in new_ls:\n"
        "    try:\n"
        "      st=json.loads(l).get('status')\n"
        "      if isinstance(st,int) and 200<=st<300:\n"
        "        ok2+=1; oks.append(l)\n"
        "      else:\n"
        "        errs.append(l)\n"
        "    except Exception:\n"
        "      errs.append(l)\n"
        "  print(f'DELTA_2XX={ok2}')\n"
        "  print(f'DELTA_ERR={len(errs)}')\n"
        "  shown=errs[:10]+oks[-(20-min(10,len(errs))):]\n"
        "  for l in shown: print('MUT='+l)\n"
    )


def _is_output_write_call(
    fn_name: str,
    args: dict[str, Any],
    expected_outputs: list[str] | None = None,
) -> bool:
    """Return True when a tool call writes to `/app/output/*` or an expected output path."""
    exp_paths = [
        str(p).strip().replace("\\", "/").lower()
        for p in (expected_outputs or [])
        if str(p).strip()
    ]
    exp_names = [os.path.basename(p) for p in exp_paths if os.path.basename(p)]

    def _mentions_output(blob: str) -> bool:
        if "/app/output/" in blob or "answer.json" in blob:
            return True
        if any(ep in blob for ep in exp_paths):
            return True
        return any(name in blob for name in exp_names)

    if fn_name in ("write_file", "edit_file"):
        raw_p = str(args.get("path", "") or "").strip()
        p_norm = raw_p.replace("\\", "/").lower()
        if is_output_path(raw_p) or p_norm == "answer.json" or p_norm.endswith("/answer.json"):
            return True
        return bool(p_norm and (p_norm in exp_paths or any(p_norm.endswith("/" + n) for n in exp_names)))
    if fn_name == "run_bash":
        cmd = str(args.get("command", "") or "").lower()
        if not _mentions_output(cmd):
            return False
        return any(
            tok in cmd
            for tok in (
                ">", "write_text", "write_bytes", "json.dump", ".write(",
                "tee ", "cp ", "mv ", "write_json", "to_csv", "to_excel",
                ".save(", "shutil.copy", "os.replace", " -o ", "--output",
            )
        )
    if fn_name == "exec_python":
        code = str(args.get("code") or args.get("script") or "").lower()
        if not _mentions_output(code):
            return False
        if any(
            tok in code
            for tok in (
                "write_text", "write_bytes", "json.dump", ".write(",
                "write_json", "shutil.copy", "os.replace", "to_csv",
                "to_excel", ".save(", "csv.writer", "dictwriter",
            )
        ):
            return True
        return bool(
            ("open(" in code or "path(" in code)
            and re.search(r"['\"](?:[wa][bt+]*|r\+)['\"]|mode\s*=\s*['\"][wa]", code)
        )
    return False


def _is_answer_json_write_call(fn_name: str, args: dict[str, Any]) -> bool:
    """Return True when a tool call is specifically writing answer.json."""
    if fn_name in ("write_file", "edit_file"):
        path = str(args.get("path") or "").replace("\\", "/").lower()
        return path == "answer.json" or path.endswith("/answer.json")
    if fn_name == "exec_python":
        blob = str(args.get("code") or args.get("script") or "").lower()
    elif fn_name == "run_bash":
        blob = str(args.get("command") or "").lower()
    else:
        return False
    return "answer.json" in blob and _is_output_write_call(fn_name, args)


def _classify_output_issues(out_check: str) -> tuple[list[str], list[str]]:
    """Delegate to structured `parse_output_report` (reads `REPORT_JSON=`, with legacy fallback)."""
    rep = parse_output_report(out_check)
    return rep.hard, rep.soft


def _rate_limit_delay_sec(attempt: int) -> float:
    return min(
        62.0,
        max(
            RATE_LIMIT_BACKOFF_SEC[min(attempt, len(RATE_LIMIT_BACKOFF_SEC) - 1)],
            61.0 - (time.time() % 60.0),
        ),
    )


def _compute_llm_cap(active_model: str, elapsed: float, soft_budget: float = TASK_SOFT_BUDGET_SEC, latency_tracker: StepLatencyTracker | None = None) -> float:
    """Compute smooth per-call LLM timeout derived from measured per-model latency."""
    if latency_tracker is not None:
        return latency_tracker.llm_cap_for(active_model, elapsed, soft_budget)
    base = 45.0 if "pro" in (active_model or "").lower() else 35.0
    rem_safe = max(12.0, (soft_budget - 10.0) - elapsed)
    return min(base, rem_safe)


def _format_budget_line(
    step_idx: int,
    elapsed: float,
    *,
    is_gui: bool = True,
    target_steps: int = MAX_STEPS,
    soft_budget: float = TASK_SOFT_BUDGET_SEC,
    finalize_at: float | None = None,
) -> str:
    """Delegate to universal proportional `helper.runtime.format_budget_line`."""
    _ = is_gui
    return _rt_format_budget_line(
        step_idx,
        elapsed,
        soft_budget=soft_budget,
        max_steps=target_steps,
        finalize_at=finalize_at,
    )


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
        if os.environ.get("VNPT_SKIP_PREINSTALL", "").strip().lower() in ("1", "true", "yes"):
            return
        try:
            modules = [module for _, module in CONTAINER_PREINSTALL_SPECS]
            probe_py = (
                "import importlib.util, json, shutil\n"
                f"mods = {modules!r}\n"
                "print(json.dumps({'missing': [m for m in mods if importlib.util.find_spec(m) is None], 'pip': shutil.which('pip3') or shutil.which('pip')}))\n"
            )
            rc, out, err = await self._exec(environment, f"python3 -c {shlex.quote(probe_py)}", timeout_sec=15)
            if rc != 0 or not out.strip():
                print(f"VNPT preinstall probe failed: {err or out}", file=sys.stderr)
                return
            probe = json.loads(out.strip().splitlines()[-1])
            missing_modules = set(probe.get("missing") or [])
            if not missing_modules or not probe.get("pip"):
                return
            missing_pkgs = [pkg for pkg, module in CONTAINER_PREINSTALL_SPECS if module in missing_modules]

            configured = os.environ.get("VNPT_WHEELHOUSE_DIR", "").strip()
            wheelhouse = pathlib.Path(configured) if configured else pathlib.Path(__file__).resolve().parents[1] / ".wheelcache" / "py312-linux"
            tar_path = pathlib.Path(f"{wheelhouse}.tar")
            temporary_tar: pathlib.Path | None = None
            try:
                if not tar_path.is_file() and wheelhouse.is_dir() and any(wheelhouse.glob("*.whl")):
                    fd, temp_name = tempfile.mkstemp(suffix=".tar", prefix="vnpt-wheelhouse-")
                    os.close(fd)
                    temporary_tar = pathlib.Path(temp_name)
                    with tarfile.open(temporary_tar, "w") as archive:
                        for whl in wheelhouse.glob("*.whl"):
                            archive.add(whl, arcname=whl.name)
                    tar_path = temporary_tar
                if tar_path.is_file():
                    try:
                        await environment.upload_file(tar_path, "/tmp/_vnpt_wheels.tar")
                        await self._exec(environment, "mkdir -p /tmp/_vnpt_wheels && tar -xf /tmp/_vnpt_wheels.tar -C /tmp/_vnpt_wheels", timeout_sec=30)
                        install = f"python3 -m pip install --root-user-action=ignore --quiet --disable-pip-version-check --no-index --find-links /tmp/_vnpt_wheels {' '.join(shlex.quote(p) for p in missing_pkgs)}"
                        irc, _, ierr = await self._exec(environment, install, timeout_sec=120)
                        if irc != 0 and "externally-managed-environment" in ierr:
                            irc, _, ierr = await self._exec(environment, install.replace("pip install ", "pip install --break-system-packages ", 1), timeout_sec=120)
                        if irc != 0:
                            print(f"VNPT offline preinstall failed: {ierr[:300]}", file=sys.stderr)
                    finally:
                        await self._exec(environment, "rm -rf /tmp/_vnpt_wheels /tmp/_vnpt_wheels.tar", timeout_sec=15)
            finally:
                if temporary_tar is not None:
                    temporary_tar.unlink(missing_ok=True)

            verify_py = (
                "import importlib.util, json\n"
                f"mods = {modules!r}\n"
                "print(json.dumps([m for m in mods if importlib.util.find_spec(m) is None]))\n"
            )
            rc, out, err = await self._exec(environment, f"python3 -c {shlex.quote(verify_py)}", timeout_sec=15)
            still_missing = list(missing_modules)
            if rc == 0 and out.strip():
                try:
                    parsed_missing = json.loads(out.strip().splitlines()[-1])
                except (TypeError, ValueError):
                    pass
                else:
                    if isinstance(parsed_missing, list):
                        still_missing = parsed_missing
            if still_missing:
                online_pkgs = [pkg for pkg, module in CONTAINER_PREINSTALL_SPECS if module in set(still_missing)]
                online = f"python3 -m pip install --root-user-action=ignore --quiet --disable-pip-version-check --no-cache-dir --timeout 20 {' '.join(shlex.quote(p) for p in online_pkgs)}"
                orc, _, oerr = await self._exec(environment, online, timeout_sec=120)
                if orc != 0 and "externally-managed-environment" in oerr:
                    orc, _, oerr = await self._exec(environment, online.replace("pip install ", "pip install --break-system-packages ", 1), timeout_sec=120)
                if orc != 0:
                    print(f"VNPT online preinstall failed: {oerr[:300]}", file=sys.stderr)
        except Exception as exc:
            print(f"VNPT preinstall skipped after error: {type(exc).__name__}: {exc}", file=sys.stderr)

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
                rc_mk, _, err_mk = await self._exec(env, f"mkdir -p {shlex.quote(parent)}", timeout_sec=45)
                if rc_mk == 124:
                    rc_mk, _, err_mk = await self._exec(env, f"mkdir -p {shlex.quote(parent)}", timeout_sec=45)
                if rc_mk != 0:
                    raise RuntimeError(f"mkdir -p {parent} failed (rc={rc_mk}): {(err_mk or '')[:200]}")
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

    async def _run_scroll_stitch(
        self,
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
            return await self._run_scroll_stitch(
                lambda a, **kw: self._run_x11_gui(env, a, display=display, **kw),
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
            return await self._run_scroll_stitch(
                lambda a, **kw: self._run_gui_desktop(env, a, **kw),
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
                rc_s, out_s, err_s = await self._exec(env, f"python3 -c {shlex.quote(_build_gui_py(sub_items, sub_need_shot))}", timeout_sec=min(45, 20 + 3 * len(sub_items)))
                if rc_s != 0:
                    return f"gui_desktop lỗi tại {start_i + 1}/{total_pl} (rc={rc_s}): {(out_s + err_s)[:1500]}", None
                if end_i in chk_indices and "SHOT_OK" in out_s:
                    cur_url_raw, _ = await self._read_image_data_url(env, "/tmp/gui_shot.png", max_dim=1280)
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
                            cur_url, cur_info = await self._overlay_grid_and_read(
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
                        data_url, shot_info = await self._overlay_grid_and_read(
                            env, "/tmp/gui_shot.png", "/tmp/gui_shot_grid.png", click_xy=click_xy, max_dim=1280,
                            thumb_out=thumb_out, prev_frame=prev_frame, frame_out=frame_out,
                            roi_diff_out=roi_diff_out, roi_stats_out=roi_stats_out,
                            overlay_ms_out=overlay_ms_out, raw_bytes_out=raw_bytes_out, grid_bytes_out=grid_bytes_out,
                        )
                        return f"EXEC {total_pl}/{total_pl} ok\n{shot_info}", data_url
                    return f"EXEC {total_pl}/{total_pl} ok", None
                start_i = end_i + 1
        rc, out, err = await self._exec(env, f"python3 -c {shlex.quote(_build_gui_py(non_shot_payloads, need_shot))}", timeout_sec=min(55, 30 + 3 * len(non_shot_payloads)))
        if rc != 0:
            return f"gui_desktop lỗi (rc={rc}): {(out + err)[:1500]}", None
        _capture_sha(out)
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
            "import base64, os, sys\n"
            f"p = {path!r}\n"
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
            "print('OK|' + mime + '|raw bytes=' + str(len(raw)))\n"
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
        raw = base64.b64decode(b64)
        try:
            from PIL import Image
        except ImportError:
            return f"data:{mime};base64,{b64}", f"Đã tải ảnh {path} (raw {mime} bytes={len(raw)})"
        try:
            with Image.open(io.BytesIO(raw)) as image:
                image.load()
                w, h = image.size
                nw, nh = w, h
                if max(w, h) > max_dim:
                    scale = max_dim / float(max(w, h))
                    nw, nh = max(1, int(w * scale)), max(1, int(h * scale))
                    image = image.resize((nw, nh), Image.LANCZOS)
                if max(w, h) > max_dim or mime != "image/png":
                    output = io.BytesIO()
                    image.save(output, format="PNG")
                    raw = output.getvalue()
                    mime = "image/png"
                info = f"{w}x{h}->{nw}x{nh} bytes={len(raw)}"
                b64 = base64.b64encode(raw).decode("ascii")
        except Exception as exc:
            info = f"raw {mime} bytes={len(raw)} note={type(exc).__name__}: {exc}"
            return f"data:{mime};base64,{b64}", f"Đã tải ảnh {path} ({info})"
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
            "issues, soft_issues, files, found_set = [], [], [], set()\n"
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
            "          soft_issues.append(f'{p}: JSON rỗng hoặc mọi danh sách đều rỗng (kiểm tra lại phân trang API total/page/offset và quy chế nguồn trước khi chốt)')\n"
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
            "          soft_issues.append(f'{p}: có {blank_tail} dòng trống ở cuối CSV')\n"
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
            "all_issues = issues + soft_issues\n"
            "print('FILES:', ', '.join(files) if files else '(rỗng)')\n"
            "if all_issues: print('ISSUES:', ' | '.join(all_issues))\n"
            "print('REPORT_JSON=' + json.dumps({'hard': issues, 'soft': soft_issues}, ensure_ascii=False))\n"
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

    async def _call_llm(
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
        request_timeout: float | None = None,
        deadline_ts: float | None = None,
        allow_long_output: bool = False,
    ) -> Any:
        working_messages = messages
        kwargs: dict[str, Any] = {
            "model": model,
            "messages": working_messages,
            "tools": tools if tools is not None else TOOL_SCHEMAS,
            "tool_choice": "required" if force_tool else "auto",
            "temperature": 0,
            "stream": False,
            "max_tokens": 8192 if use_pro_effort or allow_long_output else 4096,
            "parallel_tool_calls": True,
        }
        if use_pro_effort and "pro" in model.lower():
            kwargs["reasoning_effort"] = reasoning_effort
        elif "flash" in model.lower():
            flash_thinking = os.environ.get("VNPT_FLASH_THINKING", "0").strip().lower() not in ("0", "false", "no")
            kwargs["extra_body"] = {"chat_template_kwargs": {"enable_thinking": flash_thinking}}
            if flash_thinking:
                kwargs["max_tokens"] = max(kwargs["max_tokens"], 8192)
        elif "swift" in model.lower():
            swift_thinking = os.environ.get("VNPT_SWIFT_THINKING", "0").strip().lower() in ("1", "true", "yes")
            kwargs["extra_body"] = {"chat_template_kwargs": {"enable_thinking": swift_thinking}}
            if swift_thinking:
                kwargs["max_tokens"] = max(kwargs["max_tokens"], 8192)

        last_exc: Exception | None = None
        max_attempts = len(RATE_LIMIT_BACKOFF_SEC) + 1
        for attempt in range(max_attempts):
            try:
                create_kwargs = dict(kwargs)
                if request_timeout is not None:
                    timeout_left = request_timeout
                    if deadline_ts is not None:
                        timeout_left = min(timeout_left, deadline_ts - time.monotonic())
                    if timeout_left <= 0:
                        raise asyncio.TimeoutError()
                    create_kwargs["timeout"] = timeout_left
                return await client.chat.completions.create(**create_kwargs)
            except BadRequestError as e:
                msg = str(e).lower()
                if ("context" in msg or "token" in msg or "length" in msg) and attempt < 2:
                    working_messages = [_copy_message_shallow(m) for m in working_messages]
                    compact_with_budget(
                        working_messages,
                        ContextBudget(target_tokens=3000),
                        pinned_indices=set(pinned_indices or ()),
                        keep_images=0,
                        protect_last_image_msgs=0,
                        recent_tool_cap=1600,
                    )
                    kwargs["messages"] = working_messages
                    last_exc = e
                    continue
                raise
            except APITimeoutError:
                raise
            except (RateLimitError, InternalServerError, APIConnectionError) as e:
                last_exc = e
                if isinstance(e, InternalServerError) and "cannot identify image" in str(e).lower():
                    working_messages = [_copy_message_shallow(m) for m in working_messages]
                    _strip_last_image(working_messages)
                    kwargs["messages"] = working_messages
                if attempt >= max_attempts - 1:
                    raise
                if isinstance(e, RateLimitError):
                    delay = _rate_limit_delay_sec(attempt)
                else:
                    delay = 1.5 * (2 ** min(attempt, 3))
                sleep_delay = delay + random.uniform(0.2, 1.0)
                if deadline_ts is not None and time.monotonic() + sleep_delay >= deadline_ts:
                    raise
                await asyncio.sleep(sleep_delay)
            except APIStatusError as e:
                last_exc = e
                if e.status_code in (429, 500, 502, 503, 504) and attempt < max_attempts - 1:
                    if e.status_code == 429:
                        delay = _rate_limit_delay_sec(attempt)
                    else:
                        delay = 1.5 * (2 ** min(attempt, 3))
                    sleep_delay = delay + random.uniform(0.2, 1.0)
                    if deadline_ts is not None and time.monotonic() + sleep_delay >= deadline_ts:
                        raise
                    await asyncio.sleep(sleep_delay)
                    continue
                raise
            except APIError as e:
                last_exc = e
                if attempt >= 2:
                    raise
                await asyncio.sleep(2.0)
        assert last_exc is not None
        raise last_exc

    _call_llm_v4 = _call_llm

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
                except (asyncio.TimeoutError, APITimeoutError) as e:
                    last_exc = e
                    break
                except (RateLimitError, InternalServerError, APIConnectionError) as e:
                    last_exc = e
                    if attempt >= max_attempts - 1:
                        break
                    is_rate_limit = isinstance(e, RateLimitError)
                    delay = _rate_limit_delay_sec(attempt) if is_rate_limit else (1.5 * (2 ** min(attempt, 3)))
                    sleep_delay = delay + random.uniform(0.2, 1.0)
                    rem_budget = remaining_sec - (time.monotonic() - t_sum_start)
                    if is_rate_limit and sleep_delay > rem_budget:
                        break
                    await asyncio.sleep(min(sleep_delay, max(0.5, rem_budget)))
                except APIStatusError as e:
                    last_exc = e
                    if e.status_code in (429, 500, 502, 503, 504) and attempt < max_attempts - 1:
                        is_rate_limit = e.status_code == 429
                        delay = _rate_limit_delay_sec(attempt) if is_rate_limit else (1.5 * (2 ** min(attempt, 3)))
                        sleep_delay = delay + random.uniform(0.2, 1.0)
                        rem_budget = remaining_sec - (time.monotonic() - t_sum_start)
                        if is_rate_limit and sleep_delay > rem_budget:
                            break
                        await asyncio.sleep(min(sleep_delay, max(0.5, rem_budget)))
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
                    f"if mkdir -p {ocr_dir}; then pdftoppm -png -r 110 -f {p_start} -l {ocr_end} {shlex.quote(p)} {prefix}; _rc=$?; else _rc=$?; fi; ls -1 {prefix}*.png 2>/dev/null; exit $_rc",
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

    async def _cleanup_bg_jobs(self, env: BaseEnvironment, bg_jobs: dict[str, dict[str, Any]], *, timeout_sec: int = 8) -> None:
        pids = [j["pid"] for j in bg_jobs.values() if j["status"] == "running" and str(j["pid"]).isdigit()]
        if not pids:
            return
        kills = " ; ".join(f"kill -TERM -{p} 2>/dev/null || kill -TERM {p} 2>/dev/null || true" for p in pids)
        await self._exec(env, kills, timeout_sec=max(2, int(timeout_sec)))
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
        py_2xx_writes_out: list[int] | None = None,
    ) -> tuple[str, bool, bool, int, int]:
        """Upload & execute a Python script in one container call with host syntax check and output/mutation footer.

        Returns: (tool_text, ok, noise_this, new_cmd_counter, new_mutations_line_count)
        """
        code = str(args.get("code") or "")
        save_as = str(args.get("save_as") or "/tmp/solve.py").strip() or "/tmp/solve.py"
        py_blk = _check_python_guards(code, failed_pdf_paths or set(), global_pdf_tripped)
        if py_blk:
            ws_index.record_action(step_idx, "exec_python blocked (guard)")
            return py_blk, False, True, cmd_counter, mutations_line_count
        import_blk = check_missing_python_imports(code, ws_index.missing_packages)
        if import_blk:
            ws_index.record_action(step_idx, "exec_python blocked (missing import)")
            known_missing = set(ws_index.missing_packages)
            for missing_module in re.findall(r"`([A-Za-z_][A-Za-z0-9_]*)`", import_blk.split(". ", 1)[0]):
                if missing_module not in known_missing:
                    ws_index.record_dead_probe(f"missing_import:{missing_module}", "không có trong container")
            return import_blk, False, True, cmd_counter, mutations_line_count
        if await self._is_protected_in_container(env, save_as):
            return (
                f"CHẶN GHI TỆP GỐC (g.gate): `{save_as}` nằm trong thư mục dữ liệu gốc được bảo vệ.",
                False,
                True,
                cmd_counter,
                mutations_line_count,
            )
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
        mut_py = _build_writes_stat_py(mutations_line_count)
        inner_tsec = max(5, tsec - 3)
        run_cmd = (
            "PYTHONPATH=/tmp python3 -c 'import vnpt_kit; vnpt_kit._snap_out()' 2>/dev/null || true; "
            f"timeout -k 3 {inner_tsec} env PYTHONPATH=/tmp python3 {shlex.quote(save_as)}; __rc=$?; "
            "if [ \"$__rc\" = \"137\" ]; then __rc=124; fi; "
            f"printf '\\n{sentinel}\\nRC=%s\\n' \"$__rc\"; "
            "find /app/output -type f -printf '%p (%sB)\\n' 2>/dev/null | sort | head -n 12 | sed 's/^/OUT=/'; "
            "if [ \"$__rc\" != \"0\" ]; then find /tmp/work /tmp/work/cache -maxdepth 1 -name '*.json' -printf 'CACHE=%p (%sB)\\n' 2>/dev/null | sort | head -n 10; fi; "
            "PYTHONPATH=/tmp python3 -c 'import vnpt_kit; vnpt_kit._check_out()' 2>/dev/null || true; "
            f"python3 -c {shlex.quote(mut_py)} 2>/dev/null || true; "
            "PYTHONPATH=/tmp python3 -c 'import json, vnpt_kit; print(\"PLANS=\"+json.dumps(vnpt_kit.plan_summary(\"/tmp/work\"),ensure_ascii=False,separators=(\",\",\":\")))' 2>/dev/null || echo 'PLANS=[]'; "
            "exit \"$__rc\""
        )
        rc, out, err = await self._exec(env, run_cmd, timeout_sec=tsec)

        out_files: list[str] = []
        cache_files: list[str] = []
        new_mut_lines: list[str] = []
        regress_notes: list[str] = []
        parsed_total_lines: int | None = None
        parsed_delta_2xx: int | None = None
        body_out = out
        if sentinel in out:
            head, meta = out.rsplit(sentinel, 1)
            body_out = head.rstrip("\n")
            for ln in meta.splitlines():
                if ln.startswith("OUT="):
                    out_files.append(ln[4:].strip())
                elif ln.startswith("CACHE="):
                    cache_files.append(ln[6:].strip())
                elif ln.startswith("REGRESS="):
                    parts_r = ln[8:].strip().split("|")
                    if len(parts_r) == 4:
                        regress_notes.append(
                            f"⚠️ CẢNH BÁO THOÁI LUI OUTPUT: `{parts_r[0]}` vừa bị ghi đè từ `{parts_r[1]}B` (có dữ liệu) thành `{parts_r[2]}B` (rỗng/trống). "
                            f"Bản cũ đã sao lưu tại `{parts_r[3]}` — kiểm tra lại logic lọc hoặc khôi phục trước khi `finish`!"
                        )
                elif ln.startswith("TOTAL_LINES="):
                    val_tl = ln[12:].strip()
                    if val_tl.isdigit():
                        parsed_total_lines = int(val_tl)
                elif ln.startswith("DELTA_2XX="):
                    val_d2 = ln[10:].strip()
                    if val_d2.isdigit():
                        parsed_delta_2xx = int(val_d2)
                elif ln.startswith("MUT="):
                    ml = ln[4:].strip()
                    if ml:
                        new_mut_lines.append(ml)
                elif ln.startswith("PLANS="):
                    try:
                        plans = json.loads(ln[6:].strip())
                    except (TypeError, ValueError):
                        plans = None
                    if isinstance(plans, list):
                        ws_index.update_plan_states(plans)

        if out_files:
            real_out_paths = [x.split(" (", 1)[0].strip() for x in out_files if x.strip()]
            ws_index.sync_real_files(real_out_paths, step_idx)
            for path in real_out_paths:
                if path not in ws_index.output_files or _is_output_write_call("exec_python", args):
                    ws_index.record_output_file(path, f"written b{step_idx}")

        new_mut_count = mutations_line_count
        if parsed_total_lines is not None and parsed_total_lines > new_mut_count:
            new_mut_count = parsed_total_lines
        receipt_block = ""
        eff_delta_2xx = sum(
            1
            for line in new_mut_lines
            if _is_verified_2xx_mutation(line)
        )
        if py_2xx_writes_out is not None and (eff_delta_2xx > 0 or new_mut_lines):
            py_2xx_writes_out.append(eff_delta_2xx)
        if new_mut_lines:
            if parsed_total_lines is None:
                new_mut_count += len(new_mut_lines)
            raw_mut = "\n".join(new_mut_lines)
            receipt_block = format_mutation_receipts(raw_mut)
            for ml in new_mut_lines:
                try:
                    rec = json.loads(ml)
                    st = rec.get("status")
                    if isinstance(st, int) and 200 <= st < 400 and rec.get("ok") is not False:
                        ws_index.record_mutation(step_idx, f"{rec.get('method', 'POST')} {rec.get('url', '')}", 0)
                except ValueError:
                    pass

        combined = body_out + (f"\n[STDERR]\n{err}" if err else "")
        if rc == 124 and failed_pdf_paths is not None and any(kw in code.lower() for kw in PDF_EXTRACT_KEYWORDS):
            code_l = code.lower()
            has_pdf_to = "[pdf_timeout]" in combined.lower()
            has_other_heavy = any(
                tok in code_l
                for tok in ("load_session", "httpsession", "http_get", "get_many", "requests.", "urllib.", "re.findall", "re.search")
            )
            if has_pdf_to or not has_other_heavy:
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
        if regress_notes:
            tool_text += "\n" + "\n".join(regress_notes)
        if out_files:
            tool_text += "\n[Đầu ra /app/output]: " + ", ".join(out_files[:8])
        if receipt_block:
            tool_text += f"\n{receipt_block}"
        tool_text += _error_hint(combined)
        if rc != 0 and eff_delta_2xx >= 1:
            tool_text += (
                f"\n[PARTIAL BATCH: {eff_delta_2xx} lượt ghi đã 2xx trước khi lỗi — nạp baseline/plan bằng `load_state`, "
                "KHÔNG tính lại % trên giá trị live; chỉ ghi phần còn lại (ưu tiên `apply_plan`)]"
            )
        if eff_delta_2xx >= 1 and not getattr(self, "_form_verify_hinted", False):
            if any('"method": "POST"' in ml for ml in new_mut_lines):
                self._form_verify_hinted = True
                tool_text += (
                    "\n[XÁC MINH SAU GHI: đối chiếu trên trang/API DANH SÁCH (theo mã tham chiếu), "
                    "KHÔNG đọc lại chính biểu mẫu trống; chưa thấy bản ghi mới thì kiểm tra lại trước khi gửi thêm]"
                )
        if "filenotfounderror" in combined.lower() or "no such file or directory" in combined.lower():
            if cache_files:
                tool_text += "\nTỆP TRẠNG THÁI ĐANG CÓ: " + ", ".join(cache_files[:10]) + " (đọc bằng `load_state(key)`)"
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
        return await extract_vision_batch(
            self,
            env,
            client,
            models,
            args,
            remaining_sec=remaining_sec,
            vision_cache=vision_cache,
            ws_index=ws_index,
            ocr_file_index=ocr_file_index,
            reocr_counts=reocr_counts,
            read_file_cache=read_file_cache,
        )

    async def _collect_red_team_evidence(
        self,
        env: BaseEnvironment,
        out_check: str,
        *,
        surface_type: str = "biz_only",
        gui_write_count: int = 0,
        gui_state_change_clicks: int = 0,
        bash_write_count: int = 0,
    ) -> tuple[str, str]:
        """Run full-file deterministic audit (100% of `/app/output/` + `writes.jsonl`, 0 LLM tokens)."""
        py = build_full_output_audit_py()
        rc, out, _ = await self._exec(env, f"python3 -c {shlex.quote(py)}", timeout_sec=12)
        if rc == 0 and out.strip():
            try:
                audit_obj = json.loads(out.strip().splitlines()[-1])
                if isinstance(audit_obj, dict):
                    cl_summary = build_checklist_audit_summary(
                        audit_obj.get("checklist"),
                        surface_type=surface_type,
                        writes_total=int(audit_obj.get("writes_total") or 0),
                        bash_write_count=bash_write_count,
                        gui_write_count=gui_write_count,
                    )
                    prev_out, ev_txt = format_audit_for_verifier(
                        audit_obj,
                        out_check,
                        surface_type=surface_type,
                        gui_write_count=gui_write_count,
                        bash_write_count=bash_write_count,
                        checklist_summary=cl_summary,
                    )
                    if surface_type in ("x11", "http_gui", "gui_api"):
                        ev_txt += f"\nGUI_COUNTS: gui_write_count={gui_write_count}, gui_state_change_clicks={gui_state_change_clicks}"
                    return prev_out, ev_txt
            except (ValueError, TypeError):
                pass
        return out[:4000] if out else "", f"OUT_CHECK: {out_check}\nAUDIT_FALLBACK: rc={rc}"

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
                timeout=min(40.0, max(20.0, remaining_sec - 35.0)),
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
        t_step: float | None = None,
        action_log: ActionLog | None = None,
        gui_write_count: int = 0,
        gui_state_change_clicks: int = 0,
        bash_write_count: int = 0,
        mutations_line_count: int = 0,
        mutations_2xx_count: int | None = None,
        plan_states: dict[str, dict[str, Any]] | None = None,
        gui_zero_write_warned: bool = False,
        biz_zero_write_warned: bool = False,
    ) -> tuple[bool, str, bool, int]:
        """Always validate hashes, outputs, and running bg_jobs on EVERY finish attempt; run 1 red-team or v-pro bounce.

        Returns: (accepted, tool_text, should_bounce_pro, new_finish_audit_bounces)
        """
        self._last_soft_out_rejects = soft_out_rejects
        self._last_stale_answer_warned_for_mut = stale_answer_warned_for_mut
        self._last_gui_zero_write_warned = bool(gui_zero_write_warned)
        self._last_biz_zero_write_warned = bool(biz_zero_write_warned)
        incomplete = _incomplete_plan_msg(plan_states)
        if not finalize_mode and remaining_sec >= 45.0 and finish_audit_bounces < 2 and incomplete:
            return False, incomplete, False, finish_audit_bounces + 1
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
        has_output_files = "FILES:" in (out_check or "")
        if action_log is not None:
            if has_output_files and action_log.should_warn_stale_output(
                finalize_mode=finalize_mode,
                remaining_sec=remaining_sec,
            ):
                lw_step = action_log.mark_stale_output_warned()
                self._last_stale_answer_warned_for_mut = lw_step
                tool_text = (
                    f"CẢNH BÁO: Bạn vừa thực hiện thao tác ghi/cập nhật dữ liệu (bước {lw_step}) "
                    f"SAU lần ghi tệp `/app/output/` gần nhất (bước {action_log.last_step('output')}). "
                    "Hãy đọc lại trạng thái thật và cập nhật tệp kết quả trong `/app/output/` nếu cần trước khi gọi `finish`."
                )
                return False, tool_text, False, finish_audit_bounces
        elif (
            not finalize_mode
            and remaining_sec > 30.0
            and last_mutation_step > last_answer_write_step > 0
            and has_output_files
            and stale_answer_warned_for_mut != last_mutation_step
        ):
            self._last_stale_answer_warned_for_mut = last_mutation_step
            tool_text = (
                f"CẢNH BÁO: Bạn vừa thực hiện thao tác ghi/cập nhật dữ liệu (bước {last_mutation_step}) "
                f"SAU lần ghi tệp `/app/output/` gần nhất (bước {last_answer_write_step}). "
                "Hãy đọc lại trạng thái thật và cập nhật tệp kết quả trong `/app/output/` nếu cần trước khi gọi `finish`."
            )
            return False, tool_text, False, finish_audit_bounces
        eff_mut_2xx = mutations_line_count if mutations_2xx_count is None else mutations_2xx_count
        write_audit = None
        needs_write_audit = (
            remaining_sec >= 45.0
            and eff_mut_2xx == 0
            and not getattr(self, "_last_write_finish_warned", False)
        )
        needs_ocr_audit = remaining_sec >= 60.0 and not getattr(self, "_last_ocr_finish_warned", False)
        needs_empty_answer_audit = (
            remaining_sec >= 45.0
            and eff_mut_2xx > 0
            and not getattr(self, "_last_empty_ans_after_write_warned", False)
        )
        if needs_write_audit or needs_ocr_audit or needs_empty_answer_audit:
            audit_py = (
                "import json, os\n"
                "result={'failed':0,'ok2':0,'statuses':{},'answer_unknown':False,'answer_all_empty':False,'ocr_txt_count':0}\n"
                "p='/tmp/work/writes.jsonl'\n"
                "if os.path.isfile(p):\n"
                "  with open(p,encoding='utf-8',errors='replace') as fh:\n"
                "    for line in fh:\n"
                "      try: row=json.loads(line)\n"
                "      except (ValueError,TypeError): continue\n"
                "      if not isinstance(row,dict): continue\n"
                "      status=row.get('status'); key=str(status) if status is not None else 'unknown'\n"
                "      result['statuses'][key]=result['statuses'].get(key,0)+1\n"
                "      if row.get('ok') is False: result['failed']+=1\n"
                "      if isinstance(status,int) and 200<=status<300: result['ok2']+=1\n"
                "p='/app/output/answer.json'\n"
                "if os.path.isfile(p):\n"
                "  try:\n"
                "    with open(p,encoding='utf-8') as fh: data=json.load(fh)\n"
                "    def has_unknown(value):\n"
                "      if isinstance(value,dict): return any(str(k).lower() in ('null','unknown') or has_unknown(v) for k,v in value.items())\n"
                "      if isinstance(value,list): return any(has_unknown(v) for v in value)\n"
                "      return isinstance(value,str) and value.lower() in ('null','unknown')\n"
                "    def empty(value):\n"
                "      if value is None: return True\n"
                "      if isinstance(value,str): return not value.strip()\n"
                "      if isinstance(value,(dict,list)): return not value or all(empty(v) for v in (value.values() if isinstance(value,dict) else value))\n"
                "      return False\n"
                "    result['answer_unknown']=has_unknown(data)\n"
                "    result['answer_all_empty']=isinstance(data,(dict,list)) and empty(data)\n"
                "  except (ValueError,OSError): pass\n"
                "d='/tmp/work/ocr'\n"
                "if os.path.isdir(d): result['ocr_txt_count']=sum(1 for n in os.listdir(d) if n.lower().endswith('.txt') and os.path.isfile(os.path.join(d,n)))\n"
                "print(json.dumps(result))\n"
            )
            audit_timeout = max(3, min(8, int(remaining_sec - 35)))
            try:
                audit_rc, audit_out, _ = await self._exec(env, f"python3 -c {shlex.quote(audit_py)}", timeout_sec=audit_timeout)
            except (RuntimeError, OSError):
                audit_rc, audit_out = 1, ""
            if audit_rc == 0:
                try:
                    write_audit = json.loads(audit_out.strip().splitlines()[-1])
                except (ValueError, IndexError):
                    write_audit = None
        audit_statuses = write_audit.get("statuses", {}) if isinstance(write_audit, dict) else {}
        has_hard_write_status = any(str(k) in ("400", "405", "415", "422", "500", "501") for k in audit_statuses)
        if needs_empty_answer_audit and isinstance(write_audit, dict) and write_audit.get("answer_all_empty"):
            self._last_empty_ans_after_write_warned = True
            return False, (
                f"CẢNH BÁO KẾT QUẢ RỖNG: đã có {eff_mut_2xx} lần ghi DB thành công (HTTP 2xx), "
                "nhưng `/app/output/answer.json` chỉ chứa giá trị rỗng. Hãy đọc lại trạng thái thật từ ứng dụng/API "
                "và dựng lại `answer.json` bằng dữ liệu thực trước khi gọi `finish`."
            ), False, finish_audit_bounces
        if (
            needs_write_audit
            and isinstance(write_audit, dict)
            and write_audit.get("ok2", 0) == 0
            and (has_hard_write_status or write_audit.get("failed", 0) >= 2)
        ):
            self._last_write_finish_warned = True
            count_text = ", ".join(f"{status}: {count}" for status, count in sorted(audit_statuses.items())) or "không rõ"
            detail = (
                "Có ghi thất bại và chưa có HTTP 2xx; hãy dùng `post_json`/`put_json`/`patch_json` nếu status là 415, "
                "hoặc gọi `discover_write_endpoints`/`http_forms` để tìm endpoint ghi thật nếu gặp 501/404/405."
            )
            return False, f"CẢNH BÁO GHI DỮ LIỆU TRƯỚC KHI FINISH (từ chối mềm 1 lần): status counts: {count_text}. {detail}", False, finish_audit_bounces
        if (
            needs_ocr_audit
            and isinstance(write_audit, dict)
            and write_audit.get("answer_unknown")
        ):
            self._last_ocr_finish_warned = True
            if write_audit.get("ocr_txt_count", 0) >= 1:
                return False, "CẢNH BÁO OCR TRƯỚC KHI FINISH (từ chối mềm 1 lần): hãy đối chiếu lại các giá trị `null`/`unknown` trong `answer.json` với văn bản OCR ở `/tmp/work/ocr/*.txt`.", False, finish_audit_bounces
            return False, "CẢNH BÁO TRƯỚC KHI FINISH (từ chối mềm 1 lần): hãy kiểm tra các trường log/bảng/dữ liệu nguồn tạo ra khóa hoặc giá trị literal `null`/`unknown` trong `answer.json`.", False, finish_audit_bounces
        if (
            surface_type in ("x11", "http_gui", "gui_api")
            and gui_write_count == 0
            and gui_state_change_clicks < 2
            and eff_mut_2xx == 0
            and bash_write_count == 0
            and remaining_sec >= 40.0
            and not gui_zero_write_warned
        ):
            self._last_gui_zero_write_warned = True
            tool_text = (
                "CẢNH BÁO TRƯỚC KHI FINISH (từ chối mềm 1 lần): "
                f"Chưa thấy thao tác nhập/lưu/duyệt nào trên giao diện GUI (`gui_write_count={gui_write_count}`, `gui_state_change_clicks={gui_state_change_clicks}`) — "
                "nếu đề bài yêu cầu thay đổi/duyệt/từ chối trên ứng dụng thì hãy thực hiện và xác minh trạng thái trên UI trước khi finish; "
                "nếu chỉ yêu cầu đọc/tra cứu thì có thể finish lại."
            )
            return False, tool_text, False, finish_audit_bounces
        if (
            surface_type == "biz_only"
            and eff_mut_2xx == 0
            and bash_write_count == 0
            and remaining_sec >= 40.0
            and not biz_zero_write_warned
            and finish_audit_bounces == 0
            and (not has_output_files or not (instruction or "").strip() or _instruction_implies_system_write(instruction))
        ):
            self._last_biz_zero_write_warned = True
            tool_text = (
                "CẢNH BÁO TRƯỚC KHI FINISH (từ chối mềm 1 lần): "
                "Chưa thấy thao tác ghi/cập nhật/duyệt (write/submit) nào lên hệ thống/dữ liệu nghiệp vụ — "
                "nếu đề bài yêu cầu thay đổi/duyệt/từ chối trên API/ứng dụng thì hãy thực hiện và xác minh trạng thái trước khi finish; "
                "nếu chỉ yêu cầu đọc/tra cứu thì có thể finish lại."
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
            t_step=t_step,
        ):
            out_preview, rt_evidence = await self._collect_red_team_evidence(
                env,
                out_check,
                surface_type=surface_type,
                gui_write_count=gui_write_count,
                gui_state_change_clicks=gui_state_change_clicks,
                bash_write_count=bash_write_count,
            )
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
        self._last_write_finish_warned = False
        self._last_ocr_finish_warned = False
        self._last_empty_ans_after_write_warned = False
        self._form_verify_hinted = False
        base_url = self.model_connection.resolved_base_url
        api_key = self.model_connection.api_key
        models = _pick_models(os.environ.get("VNPTAI_MODELS"), self.model_connection.model_id)
        route_mode = os.environ.get("VNPT_ROUTE_MODE", "pro").strip().lower()

        _full_trace_on = os.environ.get("VNPT_FULL_TRACE", "").strip().lower() in ("1", "true", "yes")
        _full_trace_path = (self.logs_dir / "trace_full.jsonl") if _full_trace_on else None
        if _full_trace_path is not None:
            _full_trace_path.parent.mkdir(parents=True, exist_ok=True)
        client = AsyncOpenAI(base_url=base_url, api_key=api_key, timeout=120.0, max_retries=0)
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
        api_map = str(dossier.get("api_map") or "").strip()
        _seed_url = ""
        if api_map:
            _m_seed_url = re.search(r"https?://(?!gui\.local\b)[^/\s,;:\]\"'<>)]+", api_map, flags=re.I)
            if _m_seed_url:
                _seed_url = _m_seed_url.group(0)
        if not _seed_url and instruction:
            _cand_urls = [
                m.group(0)
                for m in re.finditer(r"https?://(?!gui\.local\b)[A-Za-z0-9._-]+(?::\d+)?", instruction, flags=re.I)
            ]
            _uniq_origins = list(dict.fromkeys(_cand_urls))
            if len(_uniq_origins) == 1:
                _seed_url = _uniq_origins[0]
        if _seed_url:
            await self._upload_text(environment, "/tmp/work/cache/http_base_url.txt", _seed_url)
        blocked_http_hosts: list[str] = []
        non_gui_hosts = [h for h in probe_hosts if h.endswith(".local") and "gui" not in h.lower()]
        _surf_parts: list[str] = []
        if has_gui_api:
            _surf_parts.append("gui_api")
        if has_x11:
            _surf_parts.append("x11")
        if probe_hosts:
            _surf_parts.append(f"hosts={','.join(probe_hosts)}")
        if api_map:
            _surf_parts.append("api_map")
        task_surface_type = detect_surface_type(" ".join(_surf_parts), instruction)
        _doc_img_exts = (".pdf", ".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp")
        has_probe_pdf_or_img = bool(
            probe_imgs
            or any(str(f).lower().endswith(_doc_img_exts) for f in probe_files)
            or "SCANNED" in (file_schema or "")
        )
        has_web_api = bool(api_map) or task_surface_type == "biz_only"
        has_docs_or_images = not (task_surface_type == "pure_cli" and not has_probe_pdf_or_img)
        is_pure_gui = surf_probed and (has_gui_api or has_x11) and not api_map
        _parallel_tools = {"run_parallel", "start_job", "check_jobs", "kill_job"}
        _vision_tools = {"extract_vision", "view_image"}
        active_tools = [
            t for t in TOOL_SCHEMAS
            if not (surf_probed and not has_gui_api and t.get("function", {}).get("name") == "gui_desktop")
            and not (surf_probed and not has_x11 and t.get("function", {}).get("name") == "x11_gui")
            and not (is_pure_gui and t.get("function", {}).get("name") in _parallel_tools)
            and not (surf_probed and task_surface_type == "pure_cli" and not has_probe_pdf_or_img and t.get("function", {}).get("name") in _vision_tools)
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
            gui_state_hint = f"### Ghi chú GUI:{schema_note}\n" if schema_note else ""

        skill_keys = select_skills(
            dossier={**dossier, "images": probe_imgs},
            instruction=instruction,
            api_map=api_map,
        )
        _skill_gui_api = bool(has_gui_api) if surf_probed else True
        _skill_x11 = bool(has_x11) if surf_probed else True
        skill_block = render_skill_block(skill_keys, has_gui_api=_skill_gui_api, has_x11=_skill_x11)
        injected_skill_keys: set[str] = set(skill_keys)

        vision_hint = ""
        if len(probe_imgs) >= 2 or "SCANNED" in file_schema:
            img_preview = ", ".join(probe_imgs[:6]) + (f" (+{len(probe_imgs) - 6})" if len(probe_imgs) > 6 else "")
            vision_hint = (
                f"### Gợi ý OCR song song:\nPhát hiện {len(probe_imgs)} ảnh"
                + (f" ({img_preview})" if img_preview else "")
                + (" và PDF scan" if "SCANNED" in file_schema else "")
                + " — gọi `extract_vision(paths=[...])` 1 lượt song song (mặc định `v-swift`, tự nâng từng ảnh mờ/lệch bảng lên `v-pro`, lưu toàn văn tại `/tmp/work/ocr/*.txt`).\n"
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
            has_web_api=has_web_api,
            has_docs_or_images=has_docs_or_images,
        )
        messages: list[dict[str, Any]] = [
            {"role": "system", "content": task_sys_prompt},
            {"role": "user", "content": user_intro},
        ]
        _skill_scan_idx = len(messages)
        pinned_indices: set[int] = set()
        immutable_indices: set[int] = set()
        noise_indices: set[int] = set()
        superseded_indices: set[int] = set()
        pinned_facts: list[str] = []
        pinned_key_to_idx: dict[str, int] = {}
        ws_index = WorkspaceIndex(env_hint=env_hint, app_files=probe_files)
        ws_index.set_missing_packages(dossier.get("missing_packages") or [])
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
        last_gui_raw_png: bytes | None = None
        last_gui_diff_pct: float | None = None
        gui_thumb_history: list[bytes] = []
        last_x11_struct: dict[str, str] | None = None
        gui_trace_dir = _resolve_gui_trace_dir(self.logs_dir)
        micro_diff_streak = 0
        visual_detail_task = needs_visual_detail(instruction)
        screen_id_map: dict[str, str] = {}
        gui_loop_epochs: dict[tuple[str, str, str], int] = {}
        last_progress_step = 0
        policy_pinned = False
        pdf_screen_sids: set[str] = set()
        last_pdf_remind_step = -10
        action_log = ActionLog()
        latency_tracker = StepLatencyTracker()
        context_budget = ContextBudget()
        progress_tracker = ProgressTracker(cooldown_steps=3)
        self._last_stale_answer_warned_for_mut = 0
        self._last_soft_out_rejects = 0
        last_type_step = -10
        last_type_submitted = False
        gui_in_error_or_loop = False
        reload_warned_for_type = -10
        prev_gui_had_clear_or_find = False
        recent_gui_img_sigs: list[str] = []
        recent_gui_states: list[tuple[str, str, tuple[int, int] | None, float | None, bool]] = []
        plan_nudge_sent = False
        blocked_gui_keys: set[str] = set()
        blocked_gui_combos: set[frozenset[str]] = set()
        recent_error_sigs: list[str] = []
        py_write_2xx_hashes: set[str] = set()
        py_idempotency_warned: set[str] = set()
        gui_inspect_streak = 0
        single_gui_action_streak = 0
        gui_explore_steps = 0
        gui_explore_nudged = False
        gui_has_mutation = False
        gui_write_count = 0
        gui_state_change_clicks = 0
        bash_write_count = 0
        exec_python_count = 0
        cache_tip_sent = False
        scroll_streak = 0
        scroll_stitch_tip_step = -10
        x11_ui_probed = False
        biz_early_write_nudged = False
        policy_pin_step = 0
        policy_writes = 0
        plan_writes_early = 0
        last_pacing_nudge = ""
        gui_stuck_count = 0
        unchanged_img_count = 0
        last_click_xy: tuple[int, int] | None = None
        escalate_next = False
        saw_image_next = False
        force_medium_next = False
        pro_cooldown = 0
        pro_turns_used = 0
        pro_turn_cap = max(0, int(os.environ.get("VNPT_PRO_TURN_CAP", "8") or "8"))
        xhigh_turns_used = 0
        xhigh_turn_cap = 2
        medium_turns_used = 0
        medium_turn_cap = 8
        medium_finalize_done = False
        finish_audit_bounces = 0
        plan_bounce_sig = ""
        plan_block_count = 0
        escalate_turns_used = 0
        empty_overwrite_warned: set[str] = set()
        gui_zero_write_warned = False
        biz_zero_write_warned = False
        last_turn_image_msgs = 0
        mutations_line_count = 0
        mutations_2xx_count = 0
        step_warn_sent = False
        finalize_mode_sent = False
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
        read_file_msg_refs: dict[tuple[Any, ...], dict[str, Any]] = {}
        read_file_restore_counts: dict[Any, int] = {}
        read_file_counts: dict[str, int] = {}
        last_sent_view_ids: set[int] = set()
        last_sent_tool_ids: set[str] = set()
        py_rewrite_no_mut_streak = 0
        last_py_save_as = ""
        last_non_gui_out_sig = ""
        last_tool_name: str | None = None
        last_tool_args: dict[str, Any] | None = None
        recent_tool_errors: deque[bool] = deque(maxlen=6)
        prev_truncated = False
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
                repeated_without_progress = prev_epoch is not None and prev_epoch == progress_tracker.progress_epoch
                if is_action:
                    gui_loop_epochs[trans_key] = progress_tracker.progress_epoch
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
                step_t0 = time.monotonic()
                elapsed = step_t0 - t0
                if elapsed > TASK_SOFT_BUDGET_SEC:
                    traj.add_step(source="system", message=f"Đạt ngưỡng thời gian mềm ({TASK_SOFT_BUDGET_SEC}s), dừng an toàn.")
                    break

                rem_sec_now = TASK_SOFT_BUDGET_SEC - elapsed
                finalize_reserve_sec = latency_tracker.finalize_threshold_sec(TASK_SOFT_BUDGET_SEC)
                finalize_mode = elapsed >= finalize_reserve_sec or step_idx >= (MAX_STEPS - 4)
                if finalize_mode and not finalize_mode_sent:
                    finalize_mode_sent = True
                    eff_mut_finalize = mutations_2xx_count or 0
                    biz_write_nudge = ""
                    if task_surface_type in ("biz_only",) and eff_mut_finalize == 0 and rem_sec_now >= 45.0:
                        biz_write_nudge = (
                            " Hiện CHƯA có ghi 2xx thành công: thực thi batch write ngay cho các mục đã xác minh "
                            "(ưu tiên `post_many` hoặc 1 script `exec_python`), rồi read-back và gọi `finish`."
                        )
                    messages.append({
                        "role": "user",
                        "content": (
                            f"[VÙNG CHỐT KẾT QUẢ — {int(elapsed)}s/{TASK_SOFT_BUDGET_SEC}s, bước {step_idx}/{MAX_STEPS}] "
                            "Dừng đọc phân trang hoặc khám phá mới. Chạy script ghi kết quả đã xác minh "
                            "(chỉ ghi `0`/`[]`/`{}` khi đã xác minh thật không có mục nào thỏa mãn), kiểm tra nhẹ (<=10s) rồi gọi `finish` ngay."
                            f"{biz_write_nudge}"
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

                # New file types surfacing mid-episode: add each missing skill module once as an
                # immutable `user` note (system prefix stays fixed; no synthetic tool messages).
                _new_skills: list[str] = []
                for _sm in messages[_skill_scan_idx:]:
                    if _sm.get("role") == "tool" and isinstance(_sm.get("content"), str):
                        _new_skills += [
                            k for k in detect_runtime_skills(_sm["content"][:6000], injected_skill_keys | set(_new_skills))
                        ]
                _skill_scan_idx = len(messages)
                if _new_skills:
                    injected_skill_keys.update(_new_skills)
                    messages.append({
                        "role": "user",
                        "content": "### Kỹ năng bổ sung (phát hiện loại tệp mới):\n"
                        + render_skill_block(_new_skills, has_gui_api=_skill_gui_api, has_x11=_skill_x11),
                    })
                    immutable_indices.add(len(messages) - 1)
                    _skill_scan_idx = len(messages)

                compact_with_budget(
                    messages,
                    context_budget,
                    immutable_indices=immutable_indices,
                    pinned_indices=pinned_indices,
                    noise_indices=noise_indices,
                    superseded_indices=superseded_indices,
                    keep_images=1,
                    protect_last_image_msgs=last_turn_image_msgs,
                )
                _step_extra: dict[str, Any] = {}
                _rstats = getattr(context_budget, "last_receipt_stats", None)
                if isinstance(_rstats, dict) and _rstats.get("candidates", 0) > 0:
                    _step_extra["receipt_stats"] = {k: v for k, v in _rstats.items() if v}
                if context_budget.last_compacted_chars > 0 or context_budget.last_rollup_count > 0:
                    _step_extra["ctx_compact"] = {
                        "chars": context_budget.last_compacted_chars,
                        "rollup": context_budget.last_rollup_count,
                    }

                _gui_surface_flag = bool(has_gui_api or has_x11)
                _gui_first_screen = bool(_gui_surface_flag and last_gui_diff_pct is None and saw_image_next)
                _gui_large_diff = bool(_gui_surface_flag and saw_image_next and last_gui_diff_pct is not None and last_gui_diff_pct >= 18.0)
                _has_effort_budget = bool(rem_sec_now >= max(90.0, 6.0 * latency_tracker.estimate_sec()))
                _esc_before_clear = escalate_next
                _pro_cd_before_clear = (pro_cooldown > 0)
                _force_med_before_clear = force_medium_next
                _saw_img_before_clear = saw_image_next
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
                if step_idx >= 2 and "plan" not in ws_index.pin_keys and not plan_nudge_sent and not finalize_mode:
                    plan_nudge_sent = True
                    transient_parts.append(
                        "[CHIẾN LƯỢC ĐẦU BÀI]: Chưa có `key='plan'`. Ghim 1 kế hoạch ngắn gồm 4 phần: "
                        "`Mục tiêu & điều kiện xong:` đủ file `/app/output/*`, thay đổi DB/UI và kiểm chứng cuối | "
                        "`Nguồn & ngoại lệ:` đọc gom song song 1 lượt rồi ghim `key='policy'` (điều kiện biên, ngày, ngưỡng, làm tròn) | "
                        "`Kế hoạch thực thi toàn bài:` kênh ghi thật, hàng đợi `N` mục, logic/công thức và sanity-check đơn vị/giá trị bất thường trước khi ghi | "
                        "`Chốt:` read-back thật trên app/API/file rồi mới ghi output/`finish`."
                    )
                if (
                    not biz_early_write_nudged
                    and not finalize_mode
                    and (elapsed >= TASK_SOFT_BUDGET_SEC * 0.38 or step_idx >= 15)
                ):
                    if task_surface_type in ("biz_only", "pure_cli"):
                        eff_mut_2xx = mutations_2xx_count or 0
                        if eff_mut_2xx == 0 and bash_write_count == 0 and action_log.last_step("output") == 0:
                            biz_early_write_nudged = True
                            escalate_next = True
                            channel_hint = (
                                " Nếu chưa biết kênh ghi: HTML → `GET` trang rồi `http_forms(html)` (action/method/tên trường); "
                                "JS/API → `discover_write_endpoints(js)`; đừng đoán URL/payload."
                                if task_surface_type == "biz_only"
                                else ""
                            )
                            transient_parts.append(
                                f"[NHỊP THỰC THI SỚM — {int(elapsed)}s/{TASK_SOFT_BUDGET_SEC}s, bước {step_idx}]: "
                                "Chưa ghi nhận thao tác ghi dữ liệu hay tệp `/app/output/*` nào. "
                                f"Hãy chuyển sang pha thực thi/xuất kết quả và xác minh sớm trước khi chạm mốc chốt.{channel_hint}"
                            )
                    elif task_surface_type in ("x11", "http_gui", "gui_api"):
                        if gui_write_count == 0 and gui_state_change_clicks < 2:
                            biz_early_write_nudged = True
                            escalate_next = True
                            transient_parts.append(
                                f"[NHỊP THỰC THI SỚM — {int(elapsed)}s/{TASK_SOFT_BUDGET_SEC}s, bước {step_idx}]: "
                                "Chưa ghi nhận thao tác nhập/lưu hay click đổi trạng thái đáng kể trên GUI. "
                                "Hãy chốt `key='plan'` và bắt đầu thực thi chuỗi thao tác + read-back sớm."
                            )
                if last_pacing_nudge and not finalize_mode:
                    transient_parts.append(last_pacing_nudge)
                    last_pacing_nudge = ""
                if recent_error_sigs:
                    transient_parts.append("[LỖI GẦN ĐÂY]: " + " | ".join(recent_error_sigs[-4:]))
                raw_pressure = context_budget.pressure(messages, basis="raw")
                view_messages = _build_windowed_messages(
                    messages,
                    immutable_indices=immutable_indices,
                    pinned_indices=pinned_indices,
                    ledger=ws_index.ledger,
                    force_by_pressure=(raw_pressure >= 1.05),
                )
                transient_block = "\n\n".join(transient_parts)
                send_messages = _attach_index_block(view_messages, transient_block)
                if view_messages is messages and context_budget.sent_pressure(send_messages) >= 1.15:
                    view_messages = _build_windowed_messages(
                        messages,
                        immutable_indices=immutable_indices,
                        pinned_indices=pinned_indices,
                        ledger=ws_index.ledger,
                        force_by_pressure=True,
                    )
                    send_messages = _attach_index_block(view_messages, transient_block)
                if _full_trace_path is not None:
                    manifest = []
                    receipt_markers = ("[biên lai:", "[tool output cũ đã rút gọn", "[tổng hợp ", "[đã gộp]")
                    for idx, item in enumerate(send_messages[:60]):
                        content = item.get("content")
                        if isinstance(content, str):
                            content_text = content
                        elif isinstance(content, list):
                            content_text = "".join(str(part.get("text") or "") for part in content if isinstance(part, dict))
                        else:
                            content_text = ""
                        tool_calls = item.get("tool_calls") or []
                        tname = ""
                        if tool_calls and isinstance(tool_calls[0], dict):
                            fn = tool_calls[0].get("function") or {}
                            tname = str(fn.get("name") or "")
                        manifest.append({
                            "i": idx,
                            "r": str(item.get("role") or "")[:4],
                            "t": tname,
                            "len": len(content_text),
                            "cmp": any(marker in content_text.lower() for marker in receipt_markers),
                        })
                    _step_extra["sent_context"] = {
                        "n_msgs": len(send_messages),
                        "windowed": bool(view_messages is not messages),
                        "dropped_msgs": max(0, len(messages) - len(view_messages)),
                        "transient_chars": len(transient_block),
                        "state_block": re.sub(
                            r"(?i)\b(cookie|authorization|api[_-]?key|token|password|session)\s*[:=]\s*(?!/(?:app|tmp|var|etc|home|root)/)[^\s,;\"'\]]+",
                            r"\1=<redacted>",
                            idx_block[:2000],
                        ),
                        "attached_chars": len(transient_block),
                        "msg_manifest": manifest,
                    }
                last_sent_view_ids = {id(m) for m in view_messages}
                last_sent_tool_ids = {
                    str(m.get("tool_call_id"))
                    for m in view_messages
                    if m.get("role") == "tool" and m.get("tool_call_id")
                }

                step_tools = active_tools
                if finalize_mode and step_idx > 10:
                    _fin_drop = {"extract_vision", "view_image", "start_job", "run_parallel"}
                    if rem_sec_now < 35.0:
                        _fin_drop |= {"gui_desktop", "x11_gui"}
                    _kept = [t for t in active_tools if t.get("function", {}).get("name") not in _fin_drop]
                    if _kept:
                        step_tools = _kept

                _sent_prompt_chars = _estimate_chars(send_messages)
                _recent_error_count = sum(recent_tool_errors)
                active_model, use_pro_effort, force_tool, step_effort, _route_reason = _select_turn_decision_with_escalate_cap(
                    models,
                    route_mode=route_mode,
                    escalate_next=_esc_before_clear,
                    pro_cooldown_active=_pro_cd_before_clear,
                    consecutive_errors=consecutive_errors,
                    saw_image_next=_saw_img_before_clear,
                    visual_detail_needed=bool(
                        visual_detail_task
                        and (last_gui_diff_pct is None or last_gui_diff_pct >= 8.0)
                    ),
                    unproductive_loop=bool(
                        gui_in_error_or_loop
                        or gui_stuck_count > 0
                        or micro_diff_streak >= 2
                    ),
                    last_tool_name=last_tool_name,
                    last_tool_args=last_tool_args,
                    finalize_mode=finalize_mode,
                    gui_prefer_pro=GUI_PREFER_PRO,
                    is_gui_surface=_gui_surface_flag,
                    gui_first_screen=_gui_first_screen,
                    gui_large_diff=_gui_large_diff,
                    prompt_chars=_sent_prompt_chars,
                    has_effort_budget=_has_effort_budget,
                    force_medium_next=_force_med_before_clear,
                    pro_turns_used=pro_turns_used,
                    pro_turn_cap=pro_turn_cap,
                    remaining_sec=rem_sec_now,
                    step_idx=step_idx,
                    plan_pinned=("plan" in ws_index.pin_keys),
                    xhigh_turns_used=xhigh_turns_used,
                    xhigh_turn_cap=xhigh_turn_cap,
                    medium_turns_used=medium_turns_used,
                    medium_turn_cap=medium_turn_cap,
                    medium_finalize_done=medium_finalize_done,
                    escalate_turns_used=escalate_turns_used,
                    escalate_turn_cap=6,
                    recent_error_count=_recent_error_count,
                )
                if _route_reason in ("escalate", "pro_cooldown", "errors", "loop"):
                    escalate_turns_used += 1
                if active_model == models["pro"]:
                    pro_turns_used += 1
                    if step_effort == "xhigh":
                        xhigh_turns_used += 1
                    elif step_effort == "medium":
                        medium_turns_used += 1
                        if finalize_mode:
                            medium_finalize_done = True
                _step_extra["route"] = _route_reason
                _step_extra["effort"] = step_effort
                _step_extra["pro_used"] = pro_turns_used
                _step_extra["xhigh_used"] = xhigh_turns_used
                _step_extra["medium_used"] = medium_turns_used
                _step_extra["est_prompt_chars"] = _sent_prompt_chars

                llm_cap = _compute_llm_cap(active_model, elapsed, soft_budget=TASK_SOFT_BUDGET_SEC, latency_tracker=latency_tracker)
                if step_effort == "xhigh" and rem_sec_now >= 60.0:
                    llm_cap = min(max(llm_cap, 75.0), rem_sec_now - 30.0)
                is_gui_surface = bool(has_gui_api or has_x11)
                if send_messages and send_messages[-1].get("role") == "user":
                    budget_ln = _format_budget_line(
                        step_idx,
                        elapsed,
                        is_gui=is_gui_surface,
                        soft_budget=TASK_SOFT_BUDGET_SEC,
                        finalize_at=finalize_reserve_sec,
                    )
                    last_u = dict(send_messages[-1])
                    if isinstance(last_u.get("content"), list):
                        last_u["content"] = [*last_u["content"], {"type": "text", "text": budget_ln}]
                    else:
                        last_u["content"] = f"{last_u.get('content') or ''}\n\n{budget_ln}".strip()
                    send_messages = [*send_messages[:-1], last_u]
                _step_extra["prompt_role_chars"] = prompt_role_chars(send_messages, step_tools)
                _step_extra["recent_tool_errors"] = _recent_error_count
                orig_model = active_model
                fallback_from: str | None = None
                _llm_t0 = time.monotonic()
                _throttled_step = False
                _stop_task_for_429 = False
                try:
                    resp = await self._call_llm(
                        client,
                        active_model,
                        send_messages,
                        tools=step_tools,
                        use_pro_effort=use_pro_effort,
                        reasoning_effort=step_effort,
                        force_tool=force_tool,
                        pinned_indices=pinned_indices,
                        request_timeout=llm_cap,
                        deadline_ts=t0 + TASK_SOFT_BUDGET_SEC,
                        allow_long_output=(last_tool_name == "exec_python" or prev_truncated),
                    )
                    _llm_dt = time.monotonic() - _llm_t0
                    latency_tracker.record_model(orig_model, _llm_dt)
                    _step_extra["llm_sec"] = round(_llm_dt, 2)
                    if _llm_dt > llm_cap:
                        _step_extra["llm_over_cap_sec"] = round(_llm_dt - llm_cap, 2)
                except (RateLimitError, APIStatusError) as e:
                    is_rate_limit = isinstance(e, RateLimitError) or (
                        isinstance(e, APIStatusError) and getattr(e, "status_code", None) == 429
                    )
                    if not is_rate_limit:
                        raise
                    _step_extra["llm_sec"] = round(time.monotonic() - _llm_t0, 2)
                    if time.monotonic() - _llm_t0 > llm_cap:
                        _step_extra["llm_over_cap_sec"] = round(time.monotonic() - _llm_t0 - llm_cap, 2)
                    recent_tool_errors.append(False)
                    traj.add_step(
                        source="system",
                        message=f"LLM 429 ở bước {step_idx}; không fallback trong bucket RPM.",
                    )
                    delay = _rate_limit_delay_sec(0) + random.uniform(0.2, 1.0)
                    if time.monotonic() + delay >= t0 + TASK_SOFT_BUDGET_SEC:
                        break
                    await asyncio.sleep(delay)
                    traj.add_step(source="system", message=f"LLM 429 ở bước {step_idx}: đã chờ mốc phút kế tiếp.")
                    _throttled_step = True
                    continue
                except (asyncio.TimeoutError, APITimeoutError):
                    latency_tracker.record_model(orig_model, llm_cap, timed_out=True)
                    _step_extra["llm_sec"] = round(time.monotonic() - _llm_t0, 2)
                    if time.monotonic() - _llm_t0 > llm_cap:
                        _step_extra["llm_over_cap_sec"] = round(time.monotonic() - _llm_t0 - llm_cap, 2)
                    _step_extra["timed_out"] = True
                    resp = None
                    elapsed_after = time.monotonic() - t0
                    rem_after = TASK_SOFT_BUDGET_SEC - elapsed_after
                    if rem_after >= 18.0:
                        fb_order = (
                            (("swift", 30.0), ("flash", 25.0))
                            if orig_model == models.get("pro") and rem_after >= 60.0
                            else (("flash", 20.0),) if rem_after < 40.0 else (("swift", 30.0), ("flash", 25.0))
                        )
                        for fb_key, fb_cap in fb_order:
                            fb_model = models.get(fb_key)
                            elapsed_fb = time.monotonic() - t0
                            rem_fb = TASK_SOFT_BUDGET_SEC - elapsed_fb
                            if not fb_model or fb_model == active_model or rem_fb < 18.0:
                                continue
                            active_model = fb_model
                            fb_timeout = min(fb_cap, max(12.0, (TASK_SOFT_BUDGET_SEC - 10.0) - elapsed_fb))
                            _fb_t0 = time.monotonic()
                            try:
                                resp = await self._call_llm(
                                    client,
                                    active_model,
                                    send_messages,
                                    tools=step_tools,
                                    use_pro_effort=False,
                                    reasoning_effort="low",
                                    force_tool=force_tool,
                                    pinned_indices=pinned_indices,
                                    request_timeout=fb_timeout,
                                    deadline_ts=t0 + TASK_SOFT_BUDGET_SEC,
                                )
                                latency_tracker.record_model(active_model, time.monotonic() - _fb_t0)
                                fallback_from = orig_model
                                break
                            except (RateLimitError, APIStatusError) as fb_e:
                                is_fb_rate_limit = isinstance(fb_e, RateLimitError) or (
                                    isinstance(fb_e, APIStatusError) and getattr(fb_e, "status_code", None) == 429
                                )
                                if not is_fb_rate_limit:
                                    raise
                                traj.add_step(
                                    source="system",
                                    message=f"LLM 429 ở fallback bước {step_idx}.",
                                )
                                delay = _rate_limit_delay_sec(0) + random.uniform(0.2, 1.0)
                                if time.monotonic() + delay >= t0 + TASK_SOFT_BUDGET_SEC:
                                    _stop_task_for_429 = True
                                    break
                                await asyncio.sleep(delay)
                                traj.add_step(source="system", message=f"LLM 429 ở fallback bước {step_idx}: đã chờ mốc phút kế tiếp.")
                                resp = None
                                _throttled_step = True
                                break
                            except (asyncio.TimeoutError, APITimeoutError):
                                latency_tracker.record_model(active_model, fb_timeout, timed_out=True)
                                continue
                    if _stop_task_for_429:
                        recent_tool_errors.append(False)
                        break
                    if _throttled_step:
                        recent_tool_errors.append(False)
                        continue
                    if resp is None:
                        recent_tool_errors.append(False)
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
                    _step_extra["fallback_from"] = fallback_from
                    traj.add_step(
                        source="system",
                        message=f"Fallback model ở bước {step_idx}: {fallback_from.split('/')[-1]} -> {active_model.split('/')[-1]} (timeout {int(llm_cap)}s).",
                    )
                last_turn_image_msgs = 0
                choice = resp.choices[0]
                finish_reason = getattr(choice, "finish_reason", None)
                _step_extra["llm_sec"] = round(time.monotonic() - _llm_t0, 2)
                prev_truncated = finish_reason == "length"
                if prev_truncated:
                    _step_extra["truncated"] = True
                msg = choice.message
                usage = getattr(resp, "usage", None)
                pt = int(getattr(usage, "prompt_tokens", 0) or 0)
                ct = int(getattr(usage, "completion_tokens", 0) or 0)
                total_in += pt
                total_out += ct
                context_budget.update_usage(
                    pt,
                    _estimate_chars(send_messages),
                    raw_chars=_estimate_chars(messages),
                )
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
                    recent_tool_errors.append(False)
                    traj.add_step(
                        source="agent",
                        model_name=active_model,
                        response_id=resp_id,
                        message=msg.content or "",
                        prompt_tokens=pt,
                        completion_tokens=ct,
                        extra=_step_extra,
                    )
                    if finish_reason == "length":
                        escalate_next = True
                        force_medium_next = True
                        pro_cooldown = max(pro_cooldown, 2)
                        nudge = (
                            "Phản hồi trước đã vượt `max_tokens` trước khi phát sinh tool call. "
                            "Hãy viết script ngắn hoặc gọi ngay 1 công cụ để tiếp tục."
                        )
                    else:
                        escalate_next = True
                        nudge = "Hãy gọi công cụ (ví dụ `exec_python`, `extract_vision`, `read_file`, `run_bash`, `edit_file`, hoặc `finish`). Có thể gọi nhiều `read_file` độc lập trong cùng một lượt."
                    messages.append({"role": "user", "content": nudge})
                    continue

                traj_tcs: list[dict[str, Any]] = []
                traj_obs: list[dict[str, Any]] = []
                pending_images: list[tuple[str, str]] = []
                should_finish = False

                prefetched_reads: dict[str, tuple[str, list[tuple[str, str]], bool, int, int]] = {}
                prefetched_vision: dict[str, tuple[str, bool, int, int]] = {}
                if len(raw_tcs) >= 2:
                    read_jobs: list[tuple[str, dict[str, Any]]] = []
                    vision_jobs: list[tuple[str, dict[str, Any]]] = []
                    seen_batch_sigs: set[str] = set()
                    for t in raw_tcs:
                        fn_name = t.function.name
                        if fn_name not in ("read_file", "extract_vision"):
                            continue
                        try:
                            pa = json.loads(t.function.arguments or "{}")
                            if not isinstance(pa, dict):
                                continue
                            if fn_name == "read_file":
                                if not str(pa.get("path", "")).strip():
                                    continue
                                sig = f"read_file:{json.dumps(pa, sort_keys=True, ensure_ascii=False)}"
                                if sig not in seen_batch_sigs and recent_sigs.count(sig) < 2:
                                    seen_batch_sigs.add(sig)
                                    read_jobs.append((t.id, pa))
                            else:
                                paths = pa.get("paths")
                                if not isinstance(paths, list) or not any(isinstance(p, str) and p.strip() for p in paths):
                                    continue
                                sig = f"extract_vision:{json.dumps(pa, sort_keys=True, ensure_ascii=False)}"
                                if sig not in seen_batch_sigs and recent_sigs.count(sig) < 2:
                                    seen_batch_sigs.add(sig)
                                    vision_jobs.append((t.id, pa))
                        except json.JSONDecodeError:
                            pass
                    prefetch_jobs: list[tuple[str, str, dict[str, Any]]] = []
                    prefetch_jobs.extend((tid, "read_file", pa) for tid, pa in read_jobs)
                    prefetch_jobs.extend((tid, "extract_vision", pa) for tid, pa in vision_jobs)
                    if len(prefetch_jobs) >= 2:
                        rem_prefetch = max(5.0, TASK_SOFT_BUDGET_SEC - (time.monotonic() - t0))

                        async def _prefetch_read(pa: dict[str, Any]) -> tuple[str, list[tuple[str, str]], bool, int, int]:
                            return await self._unified_read_file(
                                environment, client, models["swift"], instruction, pa, failed_pdf_paths, summary_cache,
                                remaining_sec=rem_prefetch,
                            )

                        async def _prefetch_vision(pa: dict[str, Any]) -> tuple[str, bool, int, int]:
                            return await self._extract_vision(
                                environment,
                                client,
                                models,
                                pa,
                                remaining_sec=rem_prefetch,
                                vision_cache=vision_cache,
                                ws_index=ws_index,
                                ocr_file_index=ocr_file_index,
                                reocr_counts=reocr_counts,
                                read_file_cache=read_file_cache,
                            )

                        res_list = await asyncio.gather(*(
                            _prefetch_read(pa) if fn_name == "read_file" else _prefetch_vision(pa)
                            for _, fn_name, pa in prefetch_jobs
                        ))
                        for (tid, fn_name, _), rtuple in zip(prefetch_jobs, res_list):
                            if fn_name == "read_file":
                                prefetched_reads[tid] = rtuple  # type: ignore[assignment]
                            else:
                                prefetched_vision[tid] = rtuple  # type: ignore[assignment]

                _turn_had_py = False
                _turn_py_big_len = 0
                _turn_py_save_as = ""
                _turn_mut_delta = 0
                _turn_out_digest = ""
                _turn_msg_start = len(messages)
                _turn_tool_error = False
                _turn_used_edit_file = False
                for tc in raw_tcs:
                    rf_cache_key_to_bind: tuple[Any, ...] | None = None
                    fn_name = tc.function.name
                    raw_args = tc.function.arguments or "{}"
                    try:
                        args = json.loads(raw_args)
                        if not isinstance(args, dict):
                            args = {}
                    except json.JSONDecodeError as je:
                        tool_text = f"Lỗi parse JSON arguments cho {fn_name}: {je}. Viết lệnh ngắn hơn, bỏ comment dài."
                        consecutive_errors += 1
                        _turn_tool_error = True
                        escalate_next = True
                        traj_tcs.append({"tool_call_id": tc.id, "function_name": fn_name, "arguments": raw_args})
                        traj_obs.append({"content": tool_text})
                        messages.append({"role": "tool", "tool_call_id": tc.id, "content": tool_text})
                        continue
                    _turn_used_edit_file = _turn_used_edit_file or fn_name == "edit_file"

                    if _is_truncated_v4(finish_reason, fn_name, args):
                        tool_text = (
                            f"OUTPUT BỊ CẮT CỤT (finish_reason={finish_reason}) hoặc thiếu tham số bắt buộc ở `{fn_name}`. "
                            "Dùng `edit_file` nếu chỉ cần sửa đoạn ngắn."
                        )
                        consecutive_errors += 1
                        _turn_tool_error = True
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
                        _turn_tool_error = True
                        escalate_next = True
                        force_medium_next = True
                        pro_cooldown = max(pro_cooldown, 2)
                        traj_obs.append({"content": tool_text})
                        messages.append({"role": "tool", "tool_call_id": tc.id, "content": tool_text})
                        noise_indices.add(len(messages) - 1)
                        continue

                    pin_this = False
                    immutable_this = False
                    noise_this = False

                    _plan_block = None
                    _plan_msg = _incomplete_plan_msg(ws_index.plan_states)
                    _plan_sig_items = tuple(
                        sorted(
                            (
                                str(k),
                                int(st.get("actionable", 0) or 0),
                                int(st.get("pending", 0) or 0),
                                int(st.get("failed", 0) or 0),
                                tuple(str(x) for x in (st.get("pending_ids") or [])),
                            )
                            for k, st in ws_index.plan_states.items()
                            if int(st.get("actionable", 0) or 0) > 0
                            and (int(st.get("pending", 0) or 0) > 0 or int(st.get("failed", 0) or 0) > 0)
                        )
                    )
                    _plan_sig = json.dumps(_plan_sig_items, ensure_ascii=False, separators=(",", ":"))
                    _exec_uses_apply_plan = fn_name == "exec_python" and "apply_plan(" in str(args.get("code") or "")
                    if (
                        fn_name in ("write_file", "edit_file", "exec_python", "run_bash")
                        and _is_answer_json_write_call(fn_name, args)
                        and not _exec_uses_apply_plan
                        and not finalize_mode
                        and rem_sec_now >= 45.0
                        and _plan_msg
                        and plan_block_count < 2
                        and plan_bounce_sig != _plan_sig
                    ):
                        _plan_block = _plan_msg
                        plan_bounce_sig = _plan_sig
                        plan_block_count += 1
                        ws_index.record_action(step_idx, "answer.json write soft-blocked (incomplete plan)")
                    if _plan_block:
                        tool_text = _plan_block
                        noise_this = True
                    elif fn_name == "pin_fact":
                        pkey = str(args.get("key", "") or "").strip().lower()
                        if bool(args.get("delete")):
                            if pkey and pkey in pinned_key_to_idx:
                                old_idx = pinned_key_to_idx.pop(pkey)
                                immutable_indices.discard(old_idx)
                                noise_indices.add(old_idx)
                                superseded_indices.add(old_idx)
                                if 0 <= old_idx < len(messages):
                                    messages[old_idx]["content"] = f"[pin_fact cho key='{pkey}' đã bị xóa]"
                                ws_index.remove_pin_key(pkey)
                                tool_text = f"Đã xóa pin_fact key='{pkey}'."
                                ws_index.record_action(step_idx, f"pin_fact del '{pkey}' => OK")
                            else:
                                tool_text = f"Không tìm thấy pin_fact key='{pkey}' để xóa."
                                ws_index.record_action(step_idx, f"pin_fact del '{pkey}' => miss")
                            consecutive_errors = 0
                        else:
                            raw_fact = str(args.get("fact", "")).strip()
                            fact = raw_fact[:PIN_FACT_MAX_CHARS]
                            if (
                                not fact
                                or len(fact) < 4
                                or fact.lower() in ("(đã ghim)", "đã ghim", "pinned", "ok", "none", "null", "n/a", "-", "...")
                            ):
                                tool_text = "Từ chối ghim nội dung rỗng hoặc placeholder; hãy cung cấp dữ liệu có cấu trúc và thông tin cụ thể. Pin hiện có được giữ nguyên."
                                consecutive_errors += 1
                                _turn_tool_error = True
                            else:
                                if pkey and pkey in pinned_key_to_idx:
                                    old_idx = pinned_key_to_idx[pkey]
                                    immutable_indices.discard(old_idx)
                                    noise_indices.add(old_idx)
                                    superseded_indices.add(old_idx)
                                    if 0 <= old_idx < len(messages):
                                        messages[old_idx]["content"] = f"[pin_fact cũ cho key='{pkey}' đã được thay thế]"
                                pinned_facts.append(fact)
                                ws_index.record_pin_key(pkey, summary=_result_gist(fact, 140))
                                progress_tracker.mark_progress()
                                last_progress_step = step_idx
                                fact_low = fact.lower()
                                if pkey in ("policy", "quy_che", "rule", "rules") or any(
                                    kw in fact_low for kw in ("quy chế", "quy_che", "policy", "điều khoản", "hạn mức")
                                ):
                                    policy_pinned = True
                                    policy_writes += 1
                                    if policy_pin_step == 0:
                                        policy_pin_step = step_idx
                                    if last_gui_img_sig and last_gui_img_sig in screen_id_map:
                                        pdf_screen_sids.add(screen_id_map[last_gui_img_sig])
                                if pkey == "plan" and step_idx <= 6:
                                    plan_writes_early += 1
                                immutable_this = True
                                trunc_note = (
                                    f"\nLƯU Ý: đã cắt ({len(raw_fact)} -> {PIN_FACT_MAX_CHARS}). Hãy tách sang `key` khác nếu cần."
                                    if len(raw_fact) > PIN_FACT_MAX_CHARS else ""
                                )
                                plan_churn_note = (
                                    "\n(Gợi ý: đọc gom xong đủ nguồn trước rồi mới cập nhật `key='plan'` 1 lần thay vì sửa sau từng tệp lẻ.)"
                                    if (pkey == "plan" and step_idx <= 6 and plan_writes_early >= 3) else ""
                                )
                                policy_repin_note = (
                                    f"\n(Lưu ý: `policy` đã ghim từ bước {policy_pin_step} — không quay lại đọc/zoom/ghim quy chế nữa; xử lý tiếp hàng đợi `[ ]` trong `key='plan'`.)"
                                    if (
                                        (pkey in ("policy", "quy_che", "rule", "rules") or "quy chế" in fact_low)
                                        and policy_writes >= 2
                                    ) else ""
                                )
                                tool_text = f"Đã ghim quy tắc #{len(pinned_facts)}" + (f" (key='{pkey}')" if pkey else "") + f": {fact}{trunc_note}{plan_churn_note}{policy_repin_note}"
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
                            prev_msg_rf = read_file_msg_refs.get(rf_key)
                            prev_content_rf = str(prev_msg_rf.get("content") or "") if prev_msg_rf is not None else ""
                            in_sent_view_rf = bool(
                                prev_msg_rf is not None
                                and (
                                    prev_step_rf == step_idx
                                    or id(prev_msg_rf) in last_sent_view_ids
                                    or (
                                        bool(prev_msg_rf.get("tool_call_id"))
                                        and str(prev_msg_rf.get("tool_call_id")) in last_sent_tool_ids
                                    )
                                )
                            )
                            still_visible_rf = bool(
                                prev_msg_rf is not None
                                and in_sent_view_rf
                                and not prev_content_rf.startswith("[biên lai:")
                                and "[đã bỏ" not in prev_content_rf
                                and "[tool output cũ đã rút gọn" not in prev_content_rf
                                and len(prev_content_rf) >= min(len(prev_txt_rf) - 40, int(len(prev_txt_rf) * 0.85))
                            )
                            if (
                                not still_visible_rf
                                and len(prev_txt_rf) <= 6000
                                and read_file_restore_counts.get(rf_key, 0) < 1
                            ):
                                read_file_restore_counts[rf_key] = read_file_restore_counts.get(rf_key, 0) + 1
                                tool_text = (
                                    f"[ĐÃ KHÔI PHỤC `{rp}` (bản đọc bước {prev_step_rf} đã bị nén khỏi ngữ cảnh — "
                                    "tối đa 1 lần khôi phục; dùng `pin_fact` hoặc `exec_python` nếu cần dùng lại)]\n"
                                    f"{prev_txt_rf}"
                                )
                                rf_cache_key_to_bind = rf_key
                            elif not still_visible_rf:
                                if "/tmp/work/ocr/" in str(rp) and str(rp).lower().endswith(".txt"):
                                    tool_text = (
                                        f"[ĐÃ HẾT LƯỢT KHÔI PHỤC `{rp}` (bước {prev_step_rf}) — "
                                        f"dùng `exec_python` hoặc `read_file('{rp}', query=...)`]"
                                    )[:160]
                                else:
                                    short_prev = _head_tail(prev_txt_rf, 1000, head_ratio=0.5) if len(prev_txt_rf) > 1000 else prev_txt_rf
                                    tool_text = (
                                        f"[KHÔNG KHÔI PHỤC LẶP `{rp}` (đã đọc bước {prev_step_rf}, đã hết lượt khôi phục nguyên văn) — "
                                        "hãy dùng `exec_python` đọc/truy vấn trực tiếp từ đĩa hoặc `pin_fact` để lưu điểm chốt]\n"
                                        f"{short_prev}"
                                    )
                            else:
                                short_prev = _head_tail(prev_txt_rf, 1000, head_ratio=0.5) if len(prev_txt_rf) > 1000 else prev_txt_rf
                                tool_text = (
                                    f"[ĐÃ ĐỌC `{rp}` Ở BƯỚC {prev_step_rf} VÀ VẪN HIỆN TRONG NGỮ CẢNH — "
                                    "KHÔNG đọc lặp; dùng `exec_python` nếu cần xử lý từ đĩa hoặc `pin_fact` để ghim]\n"
                                    f"{short_prev}"
                                )
                            imgs, ok, sp, sc = [], prev_ok_rf, 0, 0
                        elif tc.id in prefetched_reads:
                            tool_text, imgs, ok, sp, sc = prefetched_reads[tc.id]
                            if is_static_rf and ok:
                                read_file_cache[rf_key] = (step_idx, tool_text, ok)
                                rf_cache_key_to_bind = rf_key
                        else:
                            rem_rf = max(5.0, TASK_SOFT_BUDGET_SEC - (time.monotonic() - t0))
                            tool_text, imgs, ok, sp, sc = await self._unified_read_file(
                                environment, client, models["swift"], instruction, args, failed_pdf_paths, summary_cache,
                                remaining_sec=rem_rf,
                            )
                            if is_static_rf and ok:
                                read_file_cache[rf_key] = (step_idx, tool_text, ok)
                                rf_cache_key_to_bind = rf_key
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
                        _is_out_py = _is_output_write_call(fn_name, args, expected_outputs)
                        _py_blk_msg, _py_pass_note = (
                            action_log.check_output_gate(
                                elapsed=time.monotonic() - t0,
                                soft_budget=TASK_SOFT_BUDGET_SEC,
                                require_live_readback=(has_gui_api or has_x11),
                                has_gui_activity=(gui_write_count > 0 or gui_state_change_clicks >= 2),
                            )
                            if _is_out_py
                            else (None, "")
                        )
                        _py_code_hash, _py_idem_msg = (
                            ("", None)
                            if _py_blk_msg
                            else check_exec_python_idempotency(
                                str(args.get("code") or ""),
                                py_write_2xx_hashes,
                                py_idempotency_warned,
                            )
                        )
                        if _py_blk_msg:
                            tool_text = _py_blk_msg
                            ws_index.record_action(step_idx, "exec_python output soft-blocked pending readback")
                            consecutive_errors = 0
                        elif _py_idem_msg:
                            tool_text = _py_idem_msg
                            ws_index.record_action(step_idx, "exec_python idempotency soft-blocked")
                            consecutive_errors = 0
                        else:
                            rem_py = max(5.0, TASK_SOFT_BUDGET_SEC - (time.monotonic() - t0))
                            prev_muts = len(ws_index.mutations)
                            prev_mut_lines = mutations_line_count
                            _py_code_len = len(str(args.get("code") or ""))
                            _py_save = str(args.get("save_as") or "/tmp/solve.py").strip() or "/tmp/solve.py"
                            _py_2xx_out: list[int] = []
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
                                py_2xx_writes_out=_py_2xx_out,
                            )
                            _py_2xx_delta = _py_2xx_out[0] if _py_2xx_out else 0
                            _py_has_readback = _py_2xx_delta > 0 and _exec_python_has_readback(
                                str(args.get("code") or ""), tool_text
                            )
                            if _py_2xx_delta > 0:
                                mutations_2xx_count += _py_2xx_delta
                                if _py_code_hash:
                                    py_write_2xx_hashes.add(_py_code_hash)
                                    py_idempotency_warned.discard(_py_code_hash)
                            else:
                                _py_new_writes = max(0, mutations_line_count - prev_mut_lines)
                                if (
                                    (_py_new_writes >= 2 and mutations_2xx_count == 0)
                                    or _py_new_writes >= 3
                                ):
                                    tool_text += (
                                        f"\nCẢNH BÁO GHI THẤT BẠI ({_py_new_writes} lượt ghi mới không đạt HTTP 2xx): "
                                        "dừng đoán URL/payload; hãy `GET` trang quản trị/chi tiết rồi gọi `http_forms(html)` "
                                        "và `discover_write_endpoints(html)` để lấy đúng endpoint, method và trường bắt buộc."
                                    )
                                    escalate_next = True
                                    force_medium_next = True
                            if _py_pass_note:
                                tool_text += _py_pass_note
                            exec_python_count += 1
                            if exec_python_count >= 4 and not cache_tip_sent:
                                cache_tip_sent = True
                                tool_text += "\n(Mẹo cache: tái dùng trạng thái `/tmp/work/cache` qua `vnpt_kit.save_state`/`load_state` và `load_session()`.)"
                            noise_this = noise_py
                            _turn_had_py = True
                            _turn_py_big_len = max(_turn_py_big_len, _py_code_len)
                            _turn_py_save_as = _py_save
                            _verified_mut_inc = _py_2xx_delta
                            _turn_mut_delta += _verified_mut_inc
                            _turn_out_digest = hashlib.sha1((tool_text or "")[:1200].encode("utf-8", "ignore")).hexdigest()[:12]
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
                                if _verified_mut_inc > 0:
                                    action_log.record(step_idx, fn_name, "write", target="api")
                                    if _py_has_readback:
                                        action_log.record(step_idx, fn_name, "read", target="api")
                                if _is_out_py:
                                    if _verified_mut_inc > 0 or _turn_out_digest != last_non_gui_out_sig:
                                        progress_tracker.mark_progress()
                                        last_progress_step = step_idx
                                    action_log.record(step_idx, fn_name, "output", target="/app/output")
                                if _verified_mut_inc > 0 or "[Đầu ra /app/output]:" in tool_text:
                                    pin_this = True
                            else:
                                consecutive_errors += 1
                                _turn_tool_error = True
                                if task_surface_type == "biz_only":
                                    escalate_next = True
                                    if consecutive_errors >= 2 or sum(recent_tool_errors) + 1 >= 2:
                                        pro_cooldown = max(pro_cooldown, 1)
                                    force_medium_next = True

                    elif fn_name == "extract_vision":
                        rem_vis = max(5.0, TASK_SOFT_BUDGET_SEC - (time.monotonic() - t0))
                        if tc.id in prefetched_vision:
                            tool_text, ok_vis, vpt, vct = prefetched_vision[tc.id]
                        else:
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
                            _turn_tool_error = True
                            noise_this = True

                    elif fn_name == "run_bash":
                        cmd_counter += 1
                        cmd = str(args.get("command", ""))
                        _is_out_bash = _is_output_write_call(fn_name, args, expected_outputs)
                        _bash_blk_msg, _bash_pass_note = (
                            action_log.check_output_gate(
                                elapsed=time.monotonic() - t0,
                                soft_budget=TASK_SOFT_BUDGET_SEC,
                                require_live_readback=(has_gui_api or has_x11),
                                has_gui_activity=(gui_write_count > 0 or gui_state_change_clicks >= 2),
                            )
                            if _is_out_bash
                            else (None, "")
                        )
                        if _bash_blk_msg:
                            tool_text = _bash_blk_msg
                            ws_index.record_action(step_idx, "run_bash output soft-blocked pending readback")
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
                            _turn_tool_error = True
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
                            bash_new_writes = 0
                            if need_file_sync or check_mut_file:
                                sync_parts: list[str] = []
                                if need_file_sync:
                                    sync_parts.append(
                                        "find /app/output -type f -printf 'F=%T@ %p\\n' 2>/dev/null | sort -rn | head -n 6; "
                                        "find /tmp -maxdepth 2 -type f -printf 'F=%T@ %p\\n' 2>/dev/null | sort -rn | head -n 8"
                                    )
                                if is_fnf:
                                    sync_parts.append("find /tmp/work /tmp/work/cache -maxdepth 1 -name '*.json' -printf 'F=%T@ %p\\n' 2>/dev/null")
                                if check_mut_file:
                                    mut_bash_py = _build_writes_stat_py(mutations_line_count)
                                    sync_parts.append(f"python3 -c {shlex.quote(mut_bash_py)} 2>/dev/null || true")
                                _, sync_out, _ = await self._exec(environment, "; ".join(sync_parts), timeout_sec=5)
                                real_paths: list[str] = []
                                bash_muts: list[str] = []
                                bash_total_lines: int | None = None
                                bash_delta_2xx: int | None = None
                                for ln in (sync_out or "").splitlines():
                                    if ln.startswith("F="):
                                        parts_f = ln[2:].split(" ", 1)
                                        if len(parts_f) == 2 and parts_f[1].strip():
                                            real_paths.append(parts_f[1].strip())
                                    elif ln.startswith("TOTAL_LINES="):
                                        val_btl = ln[12:].strip()
                                        if val_btl.isdigit():
                                            bash_total_lines = int(val_btl)
                                    elif ln.startswith("DELTA_2XX="):
                                        val_bd2 = ln[10:].strip()
                                        if val_bd2.isdigit():
                                            bash_delta_2xx = int(val_bd2)
                                    elif ln.startswith("MUT="):
                                        ml = ln[4:].strip()
                                        if ml:
                                            bash_muts.append(ml)
                                if real_paths:
                                    ws_index.sync_real_files(real_paths, step_idx)
                                if is_fnf:
                                    tool_text += ws_index.file_hint()
                                    tool_text += ws_index.suggest_similar_paths(combined)
                                prev_ml_bash = mutations_line_count
                                if bash_total_lines is not None and bash_total_lines > mutations_line_count:
                                    mutations_line_count = bash_total_lines
                                elif bash_muts:
                                    mutations_line_count += len(bash_muts)
                                eff_bash_2xx = bash_delta_2xx if bash_delta_2xx is not None else count_2xx_writes(bash_muts)
                                mutations_2xx_count += eff_bash_2xx
                                bash_new_writes = max(0, eff_bash_2xx)
                                if bash_muts:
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
                                _turn_tool_error = True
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
                                _bash_kw_mut = any(kw in cmd_l for kw in MUTATION_KEYWORDS) and not soft_api_err
                                if _bash_kw_mut:
                                    bash_write_count += 1
                                if bash_new_writes > 0 or _bash_kw_mut:
                                    action_log.record(step_idx, fn_name, "write", target="api")
                                elif HTTP_READ_RE.search(cmd):
                                    action_log.record(step_idx, fn_name, "read", target="api")
                                if _is_out_bash:
                                    action_log.record(step_idx, fn_name, "output", target="/app/output")
                            if _bash_pass_note:
                                tool_text += _bash_pass_note
                            if rc != 0 or soft_api_err or cmd_l.lstrip().startswith(NOISE_CMD_PREFIXES):
                                noise_this = True
                            elif any(kw in cmd_l for kw in MUTATION_KEYWORDS) or any(kw in cmd_l for kw in SCHEMA_CMD_KEYWORDS):
                                pin_this = True

                    elif fn_name == "write_file":
                        p = str(args.get("path", ""))
                        content = str(args.get("content", ""))
                        _empty_json_block = None
                        _p_norm = os.path.normpath(p).replace("\\", "/")
                        if _p_norm.startswith("/app/output/") and _p_norm.lower().endswith(".json"):
                            try:
                                _new_json = json.loads(content)
                                _json_parse_ok = True
                            except (TypeError, ValueError):
                                _new_json = object()
                                _json_parse_ok = False

                            def _is_empty_json_value(value: Any) -> bool:
                                if value is None:
                                    return True
                                if isinstance(value, str):
                                    return not value.strip()
                                if isinstance(value, (list, dict)):
                                    return not value or all(_is_empty_json_value(v) for v in (value.values() if isinstance(value, dict) else value))
                                return False

                            if _json_parse_ok and _is_empty_json_value(_new_json):
                                _check_existing_py = (
                                    "import json, os\n"
                                    f"p = {p!r}\n"
                                    "result = {'exists': False}\n"
                                    "if os.path.isfile(p):\n"
                                    "  result = {'exists': True, 'size': os.path.getsize(p)}\n"
                                    "  try:\n"
                                    "    obj = json.load(open(p, encoding='utf-8'))\n"
                                    "    def empty(v):\n"
                                    "      if v is None: return True\n"
                                    "      if isinstance(v, str): return not v.strip()\n"
                                    "      if isinstance(v, (list, dict)): return not v or all(empty(x) for x in (v.values() if isinstance(v, dict) else v))\n"
                                    "      return False\n"
                                    "    result.update({'empty': empty(obj), 'kind': type(obj).__name__, 'items': len(obj) if hasattr(obj, '__len__') else 1})\n"
                                    "  except Exception: result.update({'empty': False, 'kind': 'invalid JSON'})\n"
                                    "print(json.dumps(result))\n"
                                )
                                _erc, _eout, _eerr = await self._exec(environment, f"python3 -c {shlex.quote(_check_existing_py)}", timeout_sec=10)
                                if _erc == 0 and _eout.strip():
                                    try:
                                        _existing = json.loads(_eout.strip().splitlines()[-1])
                                    except ValueError:
                                        _existing = {}
                                    if _existing.get("exists") and not _existing.get("empty") and p not in empty_overwrite_warned:
                                        empty_overwrite_warned.add(p)
                                        _empty_json_block = (
                                            f"CHẶN GHI JSON RỖNG: `{p}` hiện có {_existing.get('size', '?')} bytes, "
                                            f"dạng {_existing.get('kind', 'JSON')} với {_existing.get('items', '?')} phần tử/khóa. "
                                            "Hãy đọc và giữ dữ liệu hiện có trước khi ghi kết quả mới."
                                        )
                        _is_out_wf = _is_output_write_call(fn_name, args, expected_outputs)
                        _wf_blk_msg, _wf_pass_note = (
                            action_log.check_output_gate(
                                elapsed=time.monotonic() - t0,
                                soft_budget=TASK_SOFT_BUDGET_SEC,
                                require_live_readback=(has_gui_api or has_x11),
                                has_gui_activity=(gui_write_count > 0 or gui_state_change_clicks >= 2),
                            )
                            if _is_out_wf
                            else (None, "")
                        )
                        if _empty_json_block:
                            tool_text = _empty_json_block
                            ws_index.record_action(step_idx, f"write_file empty JSON soft-blocked {p}")
                            consecutive_errors = 0
                        elif _wf_blk_msg:
                            tool_text = _wf_blk_msg
                            ws_index.record_action(step_idx, "write_file output soft-blocked pending readback")
                            consecutive_errors = 0
                        elif await self._is_protected_in_container(environment, p):
                            tool_text = f"CHẶN GHI TỆP GỐC (g.gate): `{p}` nằm trong thư mục dữ liệu gốc được bảo vệ."
                            consecutive_errors += 1
                            _turn_tool_error = True
                            noise_this = True
                        else:
                            try:
                                await self._upload_text(environment, p, content)
                                nbytes = len(content.encode("utf-8"))
                                ws_index.record_file(p, f"{nbytes}B, bước {step_idx}")
                                ws_index.record_output_file(p, f"written b{step_idx}")
                                ws_index.record_action(step_idx, f"write_file {p} ({nbytes}B)")
                                if _is_out_wf:
                                    progress_tracker.mark_progress()
                                    last_progress_step = step_idx
                                    action_log.record(step_idx, fn_name, "output", target=p)
                                _bname = os.path.basename(p)
                                recent_sigs[:] = [s for s in recent_sigs if p not in s and (len(_bname) < 4 or _bname not in s)]
                                syn_err = _check_py_syntax(p, content)
                                if syn_err:
                                    tool_text = f"WROTE {p} {nbytes}B\n{syn_err}"
                                    consecutive_errors += 1
                                    _turn_tool_error = True
                                else:
                                    tool_text = f"WROTE {p} {nbytes}B"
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
                                                bash_write_count += 1
                                                action_log.record(step_idx, fn_name, "write", target="api")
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
                                                _turn_tool_error = True
                            except Exception as we:
                                tool_text = f"Lỗi ghi tệp {p}: {we}"
                                consecutive_errors += 1
                                _turn_tool_error = True

                    elif fn_name == "edit_file":
                        p = str(args.get("path", ""))
                        _is_out_ef = _is_output_write_call(fn_name, args, expected_outputs)
                        _ef_blk_msg, _ef_pass_note = (
                            action_log.check_output_gate(
                                elapsed=time.monotonic() - t0,
                                soft_budget=TASK_SOFT_BUDGET_SEC,
                                require_live_readback=(has_gui_api or has_x11),
                                has_gui_activity=(gui_write_count > 0 or gui_state_change_clicks >= 2),
                            )
                            if _is_out_ef
                            else (None, "")
                        )
                        if _ef_blk_msg:
                            tool_text = _ef_blk_msg
                            ws_index.record_action(step_idx, "edit_file output soft-blocked pending readback")
                            consecutive_errors = 0
                        elif await self._is_protected_in_container(environment, p):
                            tool_text = f"CHẶN SỬA TỆP GỐC (g.gate): `{p}` nằm trong thư mục dữ liệu gốc được bảo vệ."
                            consecutive_errors += 1
                            _turn_tool_error = True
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
                                ws_index.record_output_file(p, f"written b{step_idx}")
                                ws_index.record_action(step_idx, f"edit_file {p} -> OK")
                                if _is_out_ef:
                                    progress_tracker.mark_progress()
                                    last_progress_step = step_idx
                                    action_log.record(step_idx, fn_name, "output", target=p)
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
                                    _turn_tool_error = True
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
                                                bash_write_count += 1
                                                action_log.record(step_idx, fn_name, "write", target="api")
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
                                                _turn_tool_error = True
                            else:
                                tool_text = f"Lỗi edit_file {p}: {info}"
                                consecutive_errors += 1
                                _turn_tool_error = True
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
                                if has_gui_api or has_x11:
                                    gui_inspect_streak += 1
                                    if gui_inspect_streak >= 3:
                                        tool_text += (
                                            f"\n[CHIẾN LƯỢC]: Đã {gui_inspect_streak} lượt chỉ soi/cắt ảnh mà chưa thao tác app "
                                            "— chốt thông tin vào `key='policy'`/`key='gui_state'` và thực thi ngay mục đầu tiên trong `plan`."
                                        )
                                pending_images.append((p, data_url))
                                saw_image_next = True
                                consecutive_errors = 0
                                ws_index.record_action(step_idx, f"view_image {os.path.basename(p) or p} => OK")
                            else:
                                consecutive_errors += 1
                                _turn_tool_error = True
                                ws_index.record_action(step_idx, f"view_image {os.path.basename(p) or p} => ERR")

                    elif fn_name == "gui_desktop":
                        if surf_probed and not has_gui_api:
                            tool_text = (
                                "KHÔNG CÓ `gui_desktop` trong container này (`/app/.gui_token` không tồn tại khi dò đầu bài). "
                                "Đừng gọi lại `gui_desktop` — hãy dùng `exec_python` / `run_bash` / HTTP API (`vnpt_kit.HttpSession`)."
                            )
                            ws_index.record_action(step_idx, "gui_desktop blocked (no gui_token)")
                            consecutive_errors += 1
                            _turn_tool_error = True
                            noise_this = True
                        else:
                            coerced_g, coerce_err_g = coerce_gui_actions(args.get("actions"))
                            if coerce_err_g:
                                tool_text = coerce_err_g
                                ws_index.record_action(step_idx, "gui_desktop invalid actions arg")
                                consecutive_errors += 1
                                _turn_tool_error = True
                                noise_this = True
                                traj_obs.append({"content": tool_text})
                                messages.append({"role": "tool", "tool_call_id": tc.id, "content": tool_text})
                                noise_indices.add(len(messages) - 1)
                                continue
                            if coerced_g is not None:
                                args = {**args, "actions": coerced_g}
                            args = self._normalize_gui_args(args)
                            cur_gui_xy = _extract_last_click_xy(args)
                            raw_actions_g = args.get("actions")
                            if isinstance(raw_actions_g, list) and len(raw_actions_g) > 12:
                                args = {**args, "actions": raw_actions_g[:12]}
                                raw_actions_g = args["actions"]
                            seq_g = _parse_actions_arg(raw_actions_g) or [args]
                            _bad_scroll_g = any(
                                str(it.get("type") or it.get("action") or "").strip().lower() == "scroll"
                                and it.get("dy") is not None
                                and _coord_int(it.get("dy"), 0) == 0
                                for it in seq_g
                            )
                            if _bad_scroll_g:
                                tool_text = (
                                    "Lỗi `gui_desktop` scroll: `dy` phải khác 0 "
                                    "(ví dụ `dy=-5` để cuộn xuống, `dy=5` để cuộn lên; `gui.local:8000` không nhận `dx`)."
                                )
                                ws_index.record_action(step_idx, "gui_desktop invalid scroll dy=0")
                                consecutive_errors += 1
                                _turn_tool_error = True
                                noise_this = True
                                traj_obs.append({"content": tool_text})
                                messages.append({"role": "tool", "tool_call_id": tc.id, "content": tool_text})
                                noise_indices.add(len(messages) - 1)
                                continue
                            _hit_blk = find_blocked_gui_key_hits(seq_g, blocked_gui_keys, blocked_gui_combos)
                            if _hit_blk:
                                tool_text = f"CHẶN PHÍM BỊ KHÓA: sidecar GUI đã từ chối `{_hit_blk}` trước đó — đổi cách thao tác khác."
                                consecutive_errors = 0
                                traj_obs.append({"content": tool_text})
                                messages.append({"role": "tool", "tool_call_id": tc.id, "content": tool_text})
                                continue
                            if _should_soft_block_reload(
                                seq_g,
                                step_idx=step_idx,
                                last_type_step=last_type_step,
                                reload_warned_for_type=reload_warned_for_type,
                                last_type_submitted=last_type_submitted,
                                gui_mutated_since_verify=action_log.has_unverified_write,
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
                            same_state_hits_g = 0
                            pingpong_hits_g = 0
                            if cur_gui_xy is not None:
                                for _st_entry in recent_gui_states[-10:]:
                                    st_img, _, st_xy = _st_entry[0], _st_entry[1], _st_entry[2]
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
                                        f"Không click lại dải `y≈{cur_gui_xy[1]}±12px`: (1) dùng `Ctrl+F` gõ mã phiếu/nút rồi `Enter`/`Tab`; "
                                        "(2) hoặc cuộn nhẹ / chụp màn hình kiểm tra lại tọa độ `y` thật (thường lệch dòng). Cập nhật `key='plan'` trước khi thử hướng mới."
                                    )
                                    force_medium_next = True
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
                                _turn_tool_error = True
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
                            raw_bytes_g: list[bytes] = []
                            grid_bytes_g: list[bytes] | None = [] if gui_trace_dir else None
                            stitch_bytes_g: list[bytes] | None = [] if gui_trace_dir else None
                            try:
                                tool_text, data_url = await asyncio.wait_for(
                                    self._run_gui_desktop(
                                        environment,
                                        args,
                                        click_xy=cur_gui_xy,
                                        raw_hash_out=raw_hash_g,
                                        thumb_out=thumb_g,
                                        prev_frame=last_gui_frame,
                                        prev_raw_png=last_gui_raw_png,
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
                            if "ACT_HTTP_ERR" in tool_text and "400" in tool_text:
                                _new_blk_s, _new_blk_c = parse_blocked_gui_keys(tool_text)
                                blocked_gui_keys.update(_new_blk_s)
                                blocked_gui_combos.update(_new_blk_c)
                            if is_action_g and not tool_text.startswith("gui_desktop lỗi"):
                                gui_inspect_streak = 0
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
                                    settle_raw_g: list[bytes] = []
                                    settle_grid_g: list[bytes] | None = [] if gui_trace_dir else None
                                    try:
                                        _, settle_url = await asyncio.wait_for(
                                            self._run_gui_desktop(
                                                environment,
                                                {"action": "screenshot", "take_screenshot": True},
                                                click_xy=cur_gui_xy,
                                                raw_hash_out=settle_hash_g,
                                                thumb_out=settle_thumb_g,
                                                prev_frame=last_gui_frame,
                                                prev_raw_png=last_gui_raw_png,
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
                                n_eff_g = _count_effective_gui_actions(seq_g_eff)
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
                                    progress_tracker.mark_progress()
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
                                diff_note_g = "" if (not is_action_g or (change_kind_g == "unproductive_loop" and "unproductive_loop" in status_g)) else f", {change_kind_g} ({change_reason_g})"
                                if diff_pct_g is not None:
                                    diff_note_g += f", diff={diff_pct_g:.1f}%"
                                if roi_pct_g is not None and diff_pct_g is not None and diff_pct_g < 2.0:
                                    diff_note_g += f", roi={roi_pct_g:.2f}%"
                                tool_text += f"\n[MÀN HÌNH: {state_pair_g} ({status_g}{diff_note_g})]"
                                if is_noop_g:
                                    tool_text += " — KHÔNG lặp lại thao tác/tọa độ này."
                                    if "unproductive_loop" in status_g and "gui_state" not in ws_index.pin_keys:
                                        tool_text += "\n(Gợi ý thoát lặp: gọi `pin_fact(key='gui_state', fact='Đã kiểm tra: [mã/dòng -> trạng thái]')` thay vì quay vòng giữa các hàng.)"
                                cur_sid_g = screen_id_map.get(img_sig, "")
                                if "unproductive_loop" in status_g or "không lưu được" in (tool_text or "").lower():
                                    gui_in_error_or_loop = True
                                elif change_kind_g in ("local_ui", "structural", "scroll_moved"):
                                    gui_in_error_or_loop = False
                                if _is_gui_mutating_seq(seq_g_eff):
                                    if not is_noop_g:
                                        gui_has_mutation = True
                                        gui_write_count += 1
                                    action_log.record(
                                        step_idx,
                                        fn_name,
                                        "write",
                                        target="gui_desktop",
                                        ok=not is_noop_g,
                                        state_hash=img_sig,
                                        batched=n_eff_g >= 2,
                                    )
                                elif not is_action_g or _gui_seq_has_reload(seq_g_eff):
                                    action_log.record(step_idx, fn_name, "read", target="gui_desktop", state_hash=img_sig)
                                else:
                                    if not is_noop_g and is_gui_click_mutation_candidate(seq_g_eff, change_kind_g):
                                        gui_state_change_clicks += 1
                                    action_log.record(step_idx, fn_name, "nav", target="gui_desktop", state_hash=img_sig, batched=n_eff_g >= 2)
                                if _is_only_scroll_gui_call(args):
                                    scroll_streak += 1
                                    if scroll_streak >= 2 and step_idx - scroll_stitch_tip_step >= 3:
                                        scroll_stitch_tip_step = step_idx
                                        tool_text += "\n(Mẹo cuộn: dùng `action='scroll_stitch'` với `max_scrolls=3` để ghép nhiều khung thành 1 ảnh.)"
                                else:
                                    scroll_streak = 0
                                if is_action_g and not finalize_mode:
                                    if not is_noop_g and not gui_has_mutation:
                                        gui_explore_steps += 1
                                    if n_eff_g <= 1 and len(seq_g) > len(seq_g_eff):
                                        tool_text += "\n(Lưu ý: harness tự chụp ảnh cuối — không cần kèm `screenshot` trong `actions`; hãy gom >=2 thao tác thật mỗi lượt.)"
                                    single_gui_action_streak, _batch_nudge_g = _update_single_gui_streak(
                                        single_gui_action_streak,
                                        n_eff_g,
                                        step_idx,
                                        is_action=True,
                                        finalize_mode=False,
                                    )
                                    if not is_noop_g and gui_explore_steps >= 6 and not gui_has_mutation and not gui_explore_nudged:
                                        gui_explore_nudged = True
                                        _pol_tip = " Trước hết đọc & ghim `key='policy'` nếu chưa có." if not policy_pinned else ""
                                        last_pacing_nudge = (
                                            f"[CHIẾN LƯỢC GUI]: Đã {gui_explore_steps} lượt khám phá nhưng chưa xử lý mục nào.{_pol_tip} "
                                            "Dừng dò từng bước: ghi đủ danh sách mục `[m1, m2, ...]` + chuỗi thao tác mẫu vào `pin_fact(key='plan', ...)`, rồi làm dứt điểm mục đầu tiên."
                                        )
                                    elif _batch_nudge_g:
                                        last_pacing_nudge = _batch_nudge_g
                                if is_action_g and _batch_has_blind_select_submit(seq_g_eff):
                                    tool_text += "\n[XÁC MINH CHỌN]: Batch vừa bấm liên tiếp các điểm gần nhau theo chiều dọc (dạng chọn dropdown/menu rồi bấm nút ngay). Đối chiếu trên ảnh giá trị đang hiện trong ô chọn/cột mã đã lưu trước khi chuyển mục (sai thì sửa lại ngay)."
                                if any(str(a.get("type") or a.get("action") or "").strip().lower() == "type" for a in seq_g_eff):
                                    last_type_step = step_idx
                                    last_type_submitted = is_gui_submit_like(seq_g_eff, prev_had_type=False)
                                elif (
                                    last_type_step >= 0
                                    and step_idx - last_type_step <= 3
                                    and (is_gui_submit_like(seq_g_eff, prev_had_type=True) or _gui_seq_has_save(seq_g_eff))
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
                                recent_gui_img_sigs.append(img_sig)
                                if len(recent_gui_img_sigs) > 4:
                                    recent_gui_img_sigs.pop(0)
                                recent_gui_states.append((last_gui_img_sig or img_sig, call_sig[:40], cur_gui_xy, diff_pct_g, bool(is_noop_g)))
                                if len(recent_gui_states) > 12:
                                    recent_gui_states.pop(0)
                                if cur_thumb_g is not None:
                                    last_gui_thumb = cur_thumb_g
                                    gui_thumb_history.append(cur_thumb_g)
                                    if len(gui_thumb_history) > HISTORY_MAX:
                                        gui_thumb_history.pop(0)
                                if frame_g:
                                    last_gui_frame = frame_g[-1]
                                if raw_bytes_g:
                                    last_gui_raw_png = raw_bytes_g[-1]
                                last_gui_diff_pct = diff_pct_g
                                last_gui_sig, last_gui_img_sig = call_sig, img_sig
                            elif not need_shot_g and not tool_text.startswith("gui_desktop lỗi"):
                                entry_g = ws_index.record_gui_click(step_idx, args, outcome="OK (không chụp)")
                                if entry_g:
                                    ws_index.record_action(step_idx, f"gui_desktop {entry_g.split(':', 1)[-1]}")
                                else:
                                    ws_index.record_action(step_idx, "gui_desktop OK (không chụp)")
                                if _is_gui_mutating_seq(seq_g):
                                    gui_has_mutation = True
                                    gui_write_count += 1
                                    action_log.record(step_idx, fn_name, "write", target="gui_desktop")
                                consecutive_errors = 0
                            else:
                                ws_index.record_gui_click(step_idx, args, outcome="ERR")
                                ws_index.record_action(step_idx, f"gui_desktop ERR: {_result_gist(tool_text, 40)}")
                                consecutive_errors += 1
                                _turn_tool_error = True

                    elif fn_name == "x11_gui":
                        if surf_probed and not has_x11:
                            tool_text = (
                                "KHÔNG CÓ `x11_gui` trong container này (biến môi trường `DISPLAY` trống khi dò đầu bài). "
                                "Đừng gọi lại `x11_gui` — hãy dùng `exec_python` / `run_bash` / HTTP API (`vnpt_kit.HttpSession`)."
                            )
                            ws_index.record_action(step_idx, "x11_gui blocked (no DISPLAY)")
                            consecutive_errors += 1
                            _turn_tool_error = True
                            noise_this = True
                            traj_obs.append({"content": tool_text})
                            messages.append({"role": "tool", "tool_call_id": tc.id, "content": tool_text})
                            noise_indices.add(len(messages) - 1)
                            continue
                        coerced_x, coerce_err_x = coerce_gui_actions(args.get("actions"))
                        if coerce_err_x:
                            tool_text = coerce_err_x
                            ws_index.record_action(step_idx, "x11_gui invalid actions arg")
                            consecutive_errors += 1
                            _turn_tool_error = True
                            noise_this = True
                            traj_obs.append({"content": tool_text})
                            messages.append({"role": "tool", "tool_call_id": tc.id, "content": tool_text})
                            noise_indices.add(len(messages) - 1)
                            continue
                        if coerced_x is not None:
                            args = {**args, "actions": coerced_x}
                        args = self._normalize_gui_args(args)
                        cur_xy = _extract_last_click_xy(args)
                        same_state_hits_x = 0
                        pingpong_hits_x = 0
                        if cur_xy is not None:
                            for _st_entry in recent_gui_states[-10:]:
                                st_img, _, st_xy = _st_entry[0], _st_entry[1], _st_entry[2]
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
                                    f"Không click lại dải `y≈{cur_xy[1]}±12px` — dùng `Ctrl+F`, `Tab`+`Enter`, `PageDown` hoặc kiểm tra lại tọa độ `y` thật."
                                )
                                force_medium_next = True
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
                            _turn_tool_error = True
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
                            gui_mutated_since_verify=action_log.has_unverified_write,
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
                        raw_bytes_x: list[bytes] = []
                        grid_bytes_x: list[bytes] | None = [] if gui_trace_dir else None
                        stitch_bytes_x: list[bytes] | None = [] if gui_trace_dir else None
                        try:
                            tool_text, data_url = await asyncio.wait_for(
                                self._run_x11_gui(
                                    environment,
                                    args,
                                    display=x11_display,
                                    click_xy=cur_xy,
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
                        if not x11_ui_probed and not tool_text.startswith("x11_gui lỗi"):
                            x11_ui_probed = True
                            _x11_disc_py = (
                                "import json, urllib.request\n"
                                "lines = []\n"
                                "for ep in ('http://127.0.0.1:9222/json/list', 'http://127.0.0.1:9222/json'):\n"
                                "  try:\n"
                                "    with urllib.request.urlopen(ep, timeout=0.8) as r:\n"
                                "      items = json.loads(r.read().decode('utf-8','replace'))\n"
                                "      for it in (items if isinstance(items,list) else [])[:6]:\n"
                                "        t=str(it.get('title') or '')[:50]; u=str(it.get('url') or '')[:90]\n"
                                "        if t or u: lines.append(f'CDP: {t} | {u}')\n"
                                "      if lines: break\n"
                                "  except Exception: pass\n"
                                "if not lines:\n"
                                "  try:\n"
                                "    import pyatspi\n"
                                "    d = pyatspi.Registry.getDesktop(0)\n"
                                "    for i in range(min(6, d.childCount)):\n"
                                "      app = d.getChildAtIndex(i)\n"
                                "      if app and app.name: lines.append(f'AT: {app.name[:60]}')\n"
                                "  except Exception: pass\n"
                                "print('\\n'.join(lines)[:600])\n"
                            )
                            try:
                                _rc_ui, _out_ui, _ = await asyncio.wait_for(
                                    self._exec(environment, f"python3 -c {shlex.quote(_x11_disc_py)}", timeout_sec=2),
                                    timeout=2.2,
                                )
                                if _rc_ui == 0 and _out_ui.strip():
                                    tool_text += f"\n[X11 UI]\n{_out_ui.strip()[:600]}"
                            except Exception:
                                pass
                        if data_url:
                            is_action = bool(args.get("actions")) or str(args.get("action") or args.get("type") or "screenshot").strip().lower() != "screenshot"
                            if is_action and not tool_text.startswith("x11_gui lỗi"):
                                gui_inspect_streak = 0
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
                                settle_raw_x: list[bytes] = []
                                settle_grid_x: list[bytes] | None = [] if gui_trace_dir else None
                                try:
                                    _, settle_url = await asyncio.wait_for(
                                        self._run_x11_gui(
                                            environment,
                                            {"action": "screenshot"},
                                            display=x11_display,
                                            click_xy=cur_xy,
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
                            n_eff_x = _count_effective_gui_actions(seq_x_eff)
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
                                progress_tracker.mark_progress()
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
                            diff_note_x = "" if (not is_action or (change_kind_x == "unproductive_loop" and "unproductive_loop" in status_x)) else f", {change_kind_x} ({change_reason_x})"
                            if diff_pct_x is not None:
                                diff_note_x += f", diff={diff_pct_x:.1f}%"
                            if roi_pct_x is not None and diff_pct_x is not None and diff_pct_x < 2.0:
                                diff_note_x += f", roi={roi_pct_x:.2f}%"
                            tool_text += f"\n[MÀN HÌNH: {state_pair_x} ({status_x}{diff_note_x})]"
                            if is_noop_x:
                                tool_text += " — KHÔNG lặp lại thao tác/tọa độ/phím này."
                                if "unproductive_loop" in status_x and "gui_state" not in ws_index.pin_keys:
                                    tool_text += "\n(Gợi ý thoát lặp: gọi `pin_fact(key='gui_state', fact='Đã kiểm tra: [mã/dòng -> trạng thái]')` thay vì quay vòng giữa các hàng.)"
                            if "unproductive_loop" in status_x or "không lưu được" in (tool_text or "").lower():
                                gui_in_error_or_loop = True
                            elif change_kind_x in ("local_ui", "structural", "scroll_moved"):
                                gui_in_error_or_loop = False
                            if _is_gui_mutating_seq(seq_x_eff):
                                if not is_noop_x:
                                    gui_has_mutation = True
                                    gui_write_count += 1
                                action_log.record(
                                    step_idx,
                                    fn_name,
                                    "write",
                                    target="x11_gui",
                                    ok=not is_noop_x,
                                    state_hash=img_sig,
                                    batched=n_eff_x >= 2,
                                )
                            elif not is_action or _gui_seq_has_reload(seq_x_eff):
                                action_log.record(step_idx, fn_name, "read", target="x11_gui", state_hash=img_sig)
                            else:
                                if not is_noop_x and is_gui_click_mutation_candidate(seq_x_eff, change_kind_x):
                                    gui_state_change_clicks += 1
                                action_log.record(step_idx, fn_name, "nav", target="x11_gui", state_hash=img_sig, batched=n_eff_x >= 2)
                            if _is_only_scroll_gui_call(args):
                                scroll_streak += 1
                                if scroll_streak >= 2 and step_idx - scroll_stitch_tip_step >= 3:
                                    scroll_stitch_tip_step = step_idx
                                    tool_text += "\n(Mẹo cuộn: dùng `action='scroll_stitch'` với `max_scrolls=3` để ghép nhiều khung thành 1 ảnh.)"
                            else:
                                scroll_streak = 0
                            if is_action and not finalize_mode:
                                if not is_noop_x and not gui_has_mutation:
                                    gui_explore_steps += 1
                                if n_eff_x <= 1 and len(seq_x) > len(seq_x_eff):
                                    tool_text += "\n(Lưu ý: harness tự chụp ảnh cuối — không cần kèm `screenshot` trong `actions`; hãy gom >=2 thao tác thật mỗi lượt.)"
                                single_gui_action_streak, _batch_nudge_x = _update_single_gui_streak(
                                    single_gui_action_streak,
                                    n_eff_x,
                                    step_idx,
                                    is_action=True,
                                    finalize_mode=False,
                                )
                                if not is_noop_x and gui_explore_steps >= 6 and not gui_has_mutation and not gui_explore_nudged:
                                    gui_explore_nudged = True
                                    _pol_tip = " Trước hết đọc & ghim `key='policy'` nếu chưa có." if not policy_pinned else ""
                                    last_pacing_nudge = (
                                        f"[CHIẾN LƯỢC GUI]: Đã {gui_explore_steps} lượt khám phá nhưng chưa xử lý mục nào.{_pol_tip} "
                                        "Dừng dò từng bước: ghi đủ danh sách mục `[m1, m2, ...]` + chuỗi thao tác mẫu vào `pin_fact(key='plan', ...)`, rồi làm dứt điểm mục đầu tiên."
                                    )
                                elif _batch_nudge_x:
                                    last_pacing_nudge = _batch_nudge_x
                            if is_action and _batch_has_blind_select_submit(seq_x_eff):
                                tool_text += "\n[XÁC MINH CHỌN]: Batch vừa bấm liên tiếp các điểm gần nhau theo chiều dọc (dạng chọn dropdown/menu rồi bấm nút ngay). Đối chiếu trên ảnh giá trị đang hiện trong ô chọn/cột mã đã lưu trước khi chuyển mục (sai thì sửa lại ngay)."
                            if any(str(a.get("type") or a.get("action") or "").strip().lower() == "type" for a in seq_x_eff):
                                last_type_step = step_idx
                                last_type_submitted = is_gui_submit_like(seq_x_eff, prev_had_type=False)
                            elif (
                                last_type_step >= 0
                                and step_idx - last_type_step <= 3
                                and (is_gui_submit_like(seq_x_eff, prev_had_type=True) or _gui_seq_has_save(seq_x_eff))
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
                            recent_gui_img_sigs.append(img_sig)
                            if len(recent_gui_img_sigs) > 4:
                                recent_gui_img_sigs.pop(0)
                            recent_gui_states.append((last_gui_img_sig or img_sig, call_sig[:40], cur_xy, diff_pct_x, bool(is_noop_x)))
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
                            if raw_bytes_x:
                                last_gui_raw_png = raw_bytes_x[-1]
                            last_gui_diff_pct = diff_pct_x
                            last_gui_sig, last_gui_img_sig = call_sig, img_sig
                        elif not need_shot_x and not tool_text.startswith("x11_gui lỗi"):
                            entry_x = ws_index.record_gui_click(step_idx, args, outcome="OK (không chụp)")
                            if entry_x:
                                ws_index.record_action(step_idx, f"x11_gui {entry_x.split(':', 1)[-1]}")
                            else:
                                ws_index.record_action(step_idx, "x11_gui OK (không chụp)")
                            if _is_gui_mutating_seq(seq_x):
                                gui_has_mutation = True
                                gui_write_count += 1
                                action_log.record(step_idx, fn_name, "write", target="x11_gui")
                            consecutive_errors = 0
                            if cur_xy is not None:
                                last_click_xy = cur_xy
                        else:
                            ws_index.record_gui_click(step_idx, args, outcome="ERR")
                            ws_index.record_action(step_idx, f"x11_gui ERR: {_result_gist(tool_text, 40)}")
                            consecutive_errors += 1
                            _turn_tool_error = True

                    elif fn_name == "run_parallel":
                        raw_cmds = args.get("commands")
                        cmds_list = [str(c) for c in raw_cmds if str(c).strip()] if isinstance(raw_cmds, list) else []
                        if not cmds_list:
                            tool_text = "Lỗi `run_parallel`: cần danh sách `commands` không rỗng."
                            consecutive_errors += 1
                            _turn_tool_error = True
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
                            _turn_tool_error = True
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
                                _turn_tool_error = True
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
                            _turn_tool_error = True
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
                        surf_lbl = task_surface_type
                        self._last_rt_tokens = (0, 0)
                        self._last_rt_note = ""
                        _last_mut_step = action_log.last_step("write")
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
                            has_mutations=bool(ws_index.mutations or action_log.write_count > 0),
                            task_tokens=total_in + total_out,
                            soft_out_rejects=action_log.soft_output_rejects,
                            last_mutation_step=_last_mut_step,
                            last_answer_write_step=action_log.last_step("output"),
                            stale_answer_warned_for_mut=action_log.warned_stale_write_step,
                            t_step=latency_tracker.estimate_sec(),
                            action_log=action_log,
                            gui_write_count=gui_write_count,
                            gui_state_change_clicks=gui_state_change_clicks,
                            bash_write_count=bash_write_count,
                            mutations_line_count=mutations_line_count,
                            mutations_2xx_count=mutations_2xx_count,
                            plan_states=ws_index.plan_states,
                            gui_zero_write_warned=gui_zero_write_warned,
                            biz_zero_write_warned=biz_zero_write_warned,
                        )
                        action_log.soft_output_rejects = int(
                            getattr(self, "_last_soft_out_rejects", action_log.soft_output_rejects)
                        )
                        action_log.warned_stale_write_step = int(
                            getattr(self, "_last_stale_answer_warned_for_mut", action_log.warned_stale_write_step)
                        )
                        gui_zero_write_warned = bool(getattr(self, "_last_gui_zero_write_warned", gui_zero_write_warned))
                        biz_zero_write_warned = bool(getattr(self, "_last_biz_zero_write_warned", biz_zero_write_warned))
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
                            if rem_sec_now >= 120.0:
                                force_medium_next = True
                    else:
                        tool_text = (
                            f"Công cụ `{fn_name}` không tồn tại. "
                            "Hãy dùng `exec_python`, `run_bash`, `read_file`, `extract_vision`, `write_file`, `edit_file`, `pin_fact` hoặc `finish`."
                        )
                        consecutive_errors += 1
                        _turn_tool_error = True
                        noise_this = True

                    traj_obs.append({"content": _truncate(tool_text, 1200)})
                    transcript_buf.append(_format_transcript_entry(step_idx, fn_name, args, tool_text))
                    messages.append({"role": "tool", "tool_call_id": tc.id, "content": tool_text})
                    if rf_cache_key_to_bind is not None:
                        read_file_msg_refs[rf_cache_key_to_bind] = messages[-1]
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

                _tc_fn_map = {
                    str(t.get("tool_call_id") or ""): str(t.get("function_name") or "")
                    for t in traj_tcs
                }
                _tc_args_map = {
                    str(t.get("tool_call_id") or ""): (
                        t.get("arguments") if isinstance(t.get("arguments"), str)
                        else json.dumps(t.get("arguments") or {}, ensure_ascii=False, separators=(",", ":"))
                    )
                    for t in traj_tcs
                }
                for _mi in range(_turn_msg_start, len(messages)):
                    _mm = messages[_mi]
                    if _mm.get("role") != "tool" or not isinstance(_mm.get("content"), str):
                        continue
                    _m_txt = _mm["content"]
                    _m_fn = _tc_fn_map.get(str(_mm.get("tool_call_id") or ""), "")
                    _is_err_msg = (
                        (_mi in noise_indices)
                        or _m_txt.startswith(("Lỗi ", "Lỗi:", "CHẶN ", "gui_desktop lỗi", "x11_gui lỗi", "OUTPUT BỊ CẮT"))
                        or bool(re.match(r"^exit_code=[1-9]\d*\b", _m_txt))
                        or (
                            _m_fn in ("exec_python", "run_bash", "run_parallel", "gui_desktop", "x11_gui")
                            and bool(extract_error_signatures(_m_txt, max_items=1))
                        )
                    )
                    if _is_err_msg:
                        record_recent_error_sigs(recent_error_sigs, _m_fn, _m_txt, max_entries=4)
                    ws_index.ingest_tool_output(
                        step_idx, _m_fn, _tc_args_map.get(str(_mm.get("tool_call_id") or ""), ""), _m_txt
                    )

                _turn_total_sec = time.monotonic() - step_t0
                _step_extra["tool_sec"] = round(max(0.0, _turn_total_sec - float(_step_extra.get("llm_sec") or 0.0)), 2)
                if _full_trace_path is not None:
                    try:
                        _rc_txt = getattr(msg, "reasoning_content", None)
                        _ft_rec = {
                            "step_id": traj.next_step_id(),
                            "model_name": active_model,
                            "response_id": resp_id,
                            "reasoning_content": _rc_txt,
                            "message": msg.content or "",
                            "tool_calls": traj_tcs,
                            "observations_full": [
                                str(m.get("content") or "")
                                for m in messages[_turn_msg_start:]
                                if m.get("role") == "tool"
                            ],
                            "prompt_tokens": pt,
                            "completion_tokens": ct,
                            "extra": _step_extra,
                        }
                        with _full_trace_path.open("a", encoding="utf-8") as _ftf:
                            _ftf.write(json.dumps(_ft_rec, ensure_ascii=False) + "\n")
                    except Exception:
                        pass
                traj.add_step(
                    source="agent",
                    model_name=active_model,
                    response_id=resp_id,
                    message=msg.content or "",
                    tool_calls=traj_tcs,
                    observations=traj_obs,
                    prompt_tokens=pt,
                    completion_tokens=ct,
                    extra=(_step_extra or None),
                )

                # Single universal pacing/stall observer across all 4 surfaces
                _step_fns = [tc.get("function_name", "") for tc in traj_tcs]
                _gui_tcs = [tc for fn, tc in zip(_step_fns, traj_tcs) if fn in ("gui_desktop", "x11_gui")]
                _obs_kind = "meta"
                _obs_target = "side_tool"
                _obs_batched = len(_step_fns) >= 2
                _obs_hash = last_gui_img_sig or ""
                if _gui_tcs:
                    _g_args = _gui_tcs[0].get("arguments") or {}
                    _g_raw_acts = _parse_actions_arg(_g_args.get("actions"))
                    _g_acts = _strip_redundant_screenshots(
                        _g_raw_acts,
                        bool(_g_args.get("take_screenshot", True)),
                    ) if _g_raw_acts else None
                    _obs_batched = _obs_batched or bool(_g_acts and len(_g_acts) >= 2)
                    if all(_is_only_scroll_gui_call(tc.get("arguments") or {}) for tc in _gui_tcs):
                        _obs_kind, _obs_target = "nav", "gui_scroll"
                    else:
                        _g_act_name = str(
                            (_g_acts[0].get("action") or _g_acts[0].get("type"))
                            if _g_acts and len(_g_acts) == 1
                            else (_g_args.get("action") or _g_args.get("type") or "")
                        ).strip().lower()
                        if _g_act_name == "click":
                            _obs_kind, _obs_target = "write", "gui_click"
                        elif _g_act_name in ("screenshot", "key"):
                            _obs_kind, _obs_target = "read", "gui_nav"
                        else:
                            _obs_kind, _obs_target = "write", f"gui_{_g_act_name or 'act'}"
                elif len(_step_fns) == 1 and _step_fns[0] == "run_bash":
                    _obs_kind, _obs_target = "read", "cli_bash"
                elif any(fn in ("exec_python", "run_parallel", "start_job") for fn in _step_fns):
                    _obs_kind, _obs_target, _obs_batched = "write", "cli_batch", True
                elif any(fn in ("finish", "pin_fact") for fn in _step_fns) and len(_step_fns) == 1:
                    _obs_kind, _obs_target = "meta", "side_tool" if (has_gui_api or has_x11) else "meta"
                if not _gui_tcs:
                    _raw_obs = f"{len(ws_index.mutations)}|{len(traj_obs)}|" + "|".join(
                        normalize_exec_obs_for_hash(str((o or {}).get("content", "")))[:400] for o in traj_obs[:2]
                    )
                    _obs_hash = hashlib.sha1(_raw_obs.encode("utf-8", "ignore")).hexdigest()[:12]
                _out_changed = bool(_turn_out_digest and _turn_out_digest != last_non_gui_out_sig)
                _step_progressed = bool(
                    (action_log.last_step("write") == step_idx and not _gui_tcs)
                    or (action_log.last_step("output") == step_idx and (_turn_mut_delta > 0 or not _turn_had_py or _out_changed))
                    or (any(fn == "pin_fact" for fn in _step_fns) and consecutive_errors == 0)
                    or (consecutive_errors == 0 and any(fn in ("extract_vision", "write_file", "edit_file") for fn in _step_fns))
                )
                _act_sig = ""
                if _gui_tcs:
                    _act_sig = _coarse_gui_action_sig(_gui_tcs[0].get("arguments") or {})
                elif _step_fns:
                    _act_sig = ",".join(_step_fns[:3])
                _nudge = progress_tracker.observe(
                    step_idx,
                    _obs_kind,
                    target=_obs_target,
                    state_hash=_obs_hash,
                    ok=(consecutive_errors == 0),
                    progressed=_step_progressed,
                    action_sig=_act_sig,
                )
                if _nudge:
                    last_pacing_nudge = f"{last_pacing_nudge}\n\n{_nudge}" if last_pacing_nudge else _nudge
                    _unproductive_loop = bool(
                        gui_in_error_or_loop
                        or gui_stuck_count > 0
                        or micro_diff_streak >= 2
                    )
                    if not _gui_tcs and (consecutive_errors >= 1 or _unproductive_loop):
                        escalate_next = True
                        pro_cooldown = max(pro_cooldown, 1)
                        force_medium_next = True
                if _turn_mut_delta > 0 or _turn_used_edit_file:
                    py_rewrite_no_mut_streak = 0
                elif _turn_had_py and not _turn_used_edit_file and _turn_py_big_len >= 2500 and (not last_py_save_as or _turn_py_save_as == last_py_save_as):
                    py_rewrite_no_mut_streak += 1
                    if py_rewrite_no_mut_streak >= 2:
                        if task_surface_type == "biz_only":
                            last_pacing_nudge = (
                                f"(Đã viết lại script `exec_python` lớn ({_turn_py_big_len} ký tự) tại `{_turn_py_save_as}` "
                                f"{py_rewrite_no_mut_streak} lượt mà chưa ghi thêm dữ liệu HTTP/DB mới — dùng `edit_file('{_turn_py_save_as}', ...)` "
                                "để sửa đúng chỗ lỗi hoặc chạy snippet ngắn kiểm tra đầu ra thô.)"
                            )
                        else:
                            last_pacing_nudge = (
                                f"(Đã viết lại script `exec_python` lớn ({_turn_py_big_len} ký tự) tại `{_turn_py_save_as}` "
                                f"{py_rewrite_no_mut_streak} lượt liên tiếp — dùng `edit_file('{_turn_py_save_as}', ...)` "
                                "để sửa cục bộ chỗ lỗi hoặc chạy snippet ngắn kiểm tra đầu ra thô.)"
                            )
                        if "edit_file" not in last_pacing_nudge:
                            last_pacing_nudge += " Dùng `edit_file` để vá đúng chỗ."
                    if py_rewrite_no_mut_streak >= 3 and consecutive_errors >= 1:
                        escalate_next = True
                        pro_cooldown = max(pro_cooldown, 1)
                        force_medium_next = True
                if _turn_had_py and _turn_py_save_as:
                    last_py_save_as = _turn_py_save_as
                if _turn_out_digest:
                    last_non_gui_out_sig = _turn_out_digest
                recent_tool_errors.append(bool(_turn_tool_error))
                latency_tracker.record(time.monotonic() - step_t0)
                if orig_model == models.get("pro") and consecutive_errors == 0 and not _turn_tool_error:
                    pro_cooldown = 0
                    recent_tool_errors.clear()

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
                    rem_tr = float(TASK_SOFT_BUDGET_SEC) - (time.monotonic() - t0)
                    if rem_tr >= 15.0:
                        chunk: list[str] = []
                        chunk_len = 0
                        batches: list[list[str]] = []
                        for ln in transcript_buf:
                            if chunk and chunk_len + len(ln) + 1 > 10000:
                                batches.append(chunk)
                                chunk = []
                                chunk_len = 0
                            chunk.append(ln)
                            chunk_len += len(ln) + 1
                        if chunk:
                            batches.append(chunk)
                        flushed_lines = 0
                        try:
                            for b_idx, chunk_lines in enumerate(batches):
                                rem_b = float(TASK_SOFT_BUDGET_SEC) - (time.monotonic() - t0)
                                if rem_b < 15.0:
                                    break
                                tr_tsec = max(3, min(15, int(rem_b - 5)))
                                payload = "\n".join(chunk_lines)
                                prefix = "mkdir -p /tmp/work && " if b_idx == 0 else ""
                                quoted = shlex.quote(payload)
                                if len(quoted) <= 6000:
                                    rc_tr, _, _ = await self._exec(
                                        environment,
                                        f"{prefix}printf '%s\\n' {quoted} >> {TRANSCRIPT_PATH}",
                                        timeout_sec=min(10, tr_tsec),
                                    )
                                else:
                                    tmp_tr = "/tmp/work/.tr_append.tmp"
                                    qtmp = shlex.quote(tmp_tr)
                                    await self._upload_text(environment, tmp_tr, payload + "\n")
                                    rc_tr, _, _ = await self._exec(
                                        environment,
                                        f"{prefix}cat {qtmp} >> {TRANSCRIPT_PATH}; _rc=$?; rm -f {qtmp}; exit $_rc",
                                        timeout_sec=tr_tsec,
                                    )
                                if rc_tr != 0:
                                    break
                                flushed_lines += len(chunk_lines)
                        except (RuntimeError, OSError):
                            pass
                        if flushed_lines:
                            del transcript_buf[:flushed_lines]

                if should_finish:
                    break
        finally:
            _rem_total = float(TASK_DUMP_DEADLINE_SEC) - (time.monotonic() - t0)
            if _full_trace_path is not None and _rem_total >= 6.0:
                try:
                    _wd = self.logs_dir / "work_dump"
                    _wd.mkdir(parents=True, exist_ok=True)
                    _dump_py = (
                        "import glob,json,os;"
                        "rd=lambda p:open(p,'r',encoding='utf-8',errors='replace').read() if os.path.isfile(p) else None;"
                        "res={p:rd(p) for p in ['/tmp/work/writes.jsonl','/tmp/work/history.jsonl']};"
                        "res['_scripts']={p:(rd(p) or '')[:20000] for p in sorted(glob.glob('/tmp/*.py')+glob.glob('/tmp/work/*.py'))[:12] if os.path.isfile(p) and os.path.basename(p)!='vnpt_kit.py'};"
                        "print(json.dumps(res,ensure_ascii=False))"
                    )
                    _dump_cmd = f"python3 -c {shlex.quote(_dump_py)}"
                    _dump_t = max(3, min(10, int(_rem_total - 4)))
                    _rc_d, _out_d, _ = await self._exec(environment, _dump_cmd, timeout_sec=_dump_t)
                    if _rc_d == 0 and _out_d.strip():
                        _dobj = json.loads(_out_d.strip().splitlines()[-1])
                        (_wd / "work_dump.json").write_text(json.dumps(_dobj, ensure_ascii=False, indent=2), encoding="utf-8")
                except Exception:
                    pass
            _rem_cleanup = float(TASK_CLEANUP_DEADLINE_SEC) - (time.monotonic() - t0)
            if _rem_cleanup >= 4.0:
                try:
                    await self._cleanup_bg_jobs(environment, bg_jobs, timeout_sec=max(2, min(8, int(_rem_cleanup - 2))))
                except Exception:
                    pass
            await client.close()
            context.n_input_tokens = total_in
            context.n_output_tokens = total_out
            traj.flush()

