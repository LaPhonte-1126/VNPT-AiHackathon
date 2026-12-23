"""VNPT AI Hackathon 2026 Track 2 harness v3 — builds cleanly on v2.12.0 without modifying it.

Key architectural upgrades over v2.12.0:
1. Automatic Workspace Ref Index (0 extra LLM tokens):
   Tracks written/edited files, overflow files (/tmp/cmd_out_*.txt), active pin_fact keys,
   completed mutation actions (idempotency), and last 3 GUI click coordinates.
2. Targeted `edit_file` tool (exact unique search-and-replace):
   Stops agents from rewriting 6-12KB Python scripts from scratch on minor tweaks.
3. Adaptive mid-task checkpoints (step 25 and step 40):
   Checks /app/output/ and completed mutations early; escalates to v-pro if stalled.
4. Configurable routing mode via `VNPT_ROUTE_MODE`:
   - `balanced` (default): v-pro on complex step 1, errors, images, checkpoints, script writes/edits, audit.
   - `pro`: v-pro default across steps (clean A/B against balanced/swift under equal 150M quota).
   - `swift`: mirrors v2.12.0 routing for apples-to-apples comparisons.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import pathlib
import random
import re
import shlex
import time
from dataclasses import dataclass, field
from typing import Any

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

from .agent_v2 import (
    BINARY_IMAGE_EXTS,
    BINARY_SHEET_EXTS,
    MAX_HISTORY_CHARS,
    MAX_STEPS,
    MAX_TOOL_OUT_CHARS,
    MUTATION_KEYWORDS,
    NOISE_CMD_PREFIXES,
    OVERFLOW_CAT_RE,
    PIN_FACT_MAX_CHARS,
    POLICY_KEYWORDS,
    RATE_LIMIT_BACKOFF_SEC,
    REQUIRED_TOOL_ARGS,
    SCHEMA_CMD_KEYWORDS,
    STEP_WARN_AT,
    TASK_SOFT_BUDGET_SEC,
    VNPTBuilderAgentV2,
    _compact_messages,
    _estimate_chars,
    _is_soft_api_error,
    _is_truncated_tool_call,
    _pick_models,
    _strip_last_image,
    _truncate,
)
from .tools_v3 import SYSTEM_PROMPT_V3, TOOL_SCHEMAS_V3
from .trajectory import TrajectoryWriter

REQUIRED_TOOL_ARGS_V3 = {
    **REQUIRED_TOOL_ARGS,
    "edit_file": "path",
}
CHECKPOINT_STEPS = (25, 40)
COMPLEX_KEYWORDS_V3 = (
    "đối chiếu", "xếp lịch", "ưu tiên", "quy chế", "thứ tự", "hoàn tiền", "hủy", "đổi đơn", "b2b", "dự thầu",
    "chấm công", "bảng lương", "thuế", "kiểm kê", "phiếu chi", "bảng mã", "tcvn", "vni",
)
URL_RE = re.compile(r"https?://[^\s'\"<>]+", re.IGNORECASE)
HTML_ERROR_RE = re.compile(
    r"<title>\s*(?:không tìm thấy|lỗi)\b"
    r"|404\s+not\s+found"
    r"|500\s+internal\s+server\s+error"
    r"|403\s+forbidden"
    r"|502\s+bad\s+gateway",
    re.IGNORECASE,
)


PDF_EXTRACT_KEYWORDS = ("pdftotext", "pypdf", "pdfplumber", "fitz", "pymupdf")
PDF_PATH_RE = re.compile(r"[^\s'\"<>]+\.pdf\b", re.IGNORECASE)
LOGIN_WALL_RE = re.compile(
    r"<form[^>]*action=['\"]?[^'\"]*(?:login|dang-?nhap|signin|auth)"
    r"|<title>[^<]*(?:đăng nhập|login|sign\s*in)[^<]*</title>[\s\S]{0,2000}<input[^>]+type=['\"]?password['\"]?",
    re.IGNORECASE,
)
FINALIZE_RESERVE_SEC = 480
FINALIZE_STEP_AT = 58


def _safe_int(value: Any, default: int) -> int:
    try:
        return int(value) if value is not None else default
    except (TypeError, ValueError):
        return default


def _cap_timeout(requested: Any, remaining_sec: float, *, default: int = 45, hard_cap: int = 60) -> int:
    req = max(5, min(_safe_int(requested, default), hard_cap))
    return max(5, min(req, int(max(5.0, remaining_sec))))


def _timeout_hint(cmd: str, rc: int) -> str:
    if rc != 124:
        return ""
    cmd_l = cmd.lower()
    if any(kw in cmd_l for kw in PDF_EXTRACT_KEYWORDS):
        return (
            "\nGỢI Ý TIMEOUT PDF: Tệp PDF bị treo khi trích text (có thể quá nặng hoặc lỗi cấu trúc). "
            "DỪNG thử lại `pdftotext`/`pypdf`/`pdfplumber`; hãy kiểm tra kích thước bằng `ls -lh`, "
            "sau đó thử `pdftoppm -f 1 -l 3 -r 100` + `view_image` hoặc chuyển sang phần dữ liệu khác."
        )
    if any(kw in cmd_l for kw in MUTATION_KEYWORDS):
        return (
            "\nCẢNH BÁO TIMEOUT POST/GHI: Lệnh ghi dữ liệu bị quá giờ — có thể máy chủ ĐÃ xử lý xong hoặc đang nghẽn. "
            "HÃY kiểm tra lại danh sách/trạng thái bằng GET trước khi gửi lại để tránh tạo trùng."
        )
    return ""


HTTP_METHOD_RE = re.compile(r"(?:-X|--request)\s+['\"]?(POST|PUT|PATCH|DELETE)['\"]?", re.IGNORECASE)
CURL_DATA_RE = re.compile(r"(?:-d|--data|--data-raw|--data-binary|--data-urlencode)\s+(?:'([^']*)'|\"([^\"]*)\"|(\S+))")


def _mutation_fingerprint(cmd: str) -> str | None:
    """Build a deterministic fingerprint for HTTP mutation commands (POST/PUT/PATCH/DELETE)."""
    m_url = URL_RE.search(cmd)
    if not m_url:
        return None
    m_method = HTTP_METHOD_RE.search(cmd)
    data_parts = [next(g for g in m.groups() if g is not None) for m in CURL_DATA_RE.finditer(cmd)]
    if not m_method and not data_parts:
        return None
    method = (m_method.group(1) if m_method else "POST").upper()
    url = m_url.group(0).rstrip("'\")")
    norm_parts: list[str] = []
    for part in data_parts:
        ps = part.strip()
        if ps.startswith(("{", "[")):
            try:
                norm_parts.append(json.dumps(json.loads(ps), sort_keys=True, ensure_ascii=False, separators=(",", ":")))
                continue
            except Exception:
                pass
        norm_parts.append(part)
    payload = "&".join(norm_parts)
    raw = f"{method}|{url}|{payload}"
    return hashlib.sha1(raw.encode("utf-8", "ignore")).hexdigest()[:16]


def _extract_pdf_paths(cmd: str) -> list[str]:
    return [m.group(0).strip().lower() for m in PDF_PATH_RE.finditer(cmd)]


def _should_block_pdf_retry(cmd: str, failed_pdfs: set[str], global_pdf_tripped: bool) -> bool:
    cmd_l = cmd.lower()
    if "get_pixmap" in cmd_l or "pdftoppm" in cmd_l:
        return False
    if not any(kw in cmd_l for kw in PDF_EXTRACT_KEYWORDS):
        return False
    if global_pdf_tripped:
        return True
    paths = _extract_pdf_paths(cmd)
    return any(p in failed_pdfs for p in paths)


def _is_soft_html_or_api_error(rc: int, text: str) -> bool:
    """Detect API/HTML failures that exit 0 (short JSON errors or HTML error/login pages)."""
    if rc != 0:
        return False
    if _is_soft_api_error(rc, text):
        return True
    s = (text or "").strip()
    if not s:
        return False
    head = s[:2500]
    return bool(HTML_ERROR_RE.search(head) or LOGIN_WALL_RE.search(head))


def _is_truncated_v3(finish_reason: str | None, fn_name: str, args: dict[str, Any]) -> bool:
    if finish_reason == "length":
        return True
    req = REQUIRED_TOOL_ARGS_V3.get(fn_name)
    if req and not str(args.get(req, "")).strip():
        return True
    if fn_name == "edit_file" and not str(args.get("target", "")):
        return True
    return False


def _checkpoint_prompt(
    step_idx: int,
    *,
    is_gui: bool,
    out_check: str = "",
    has_mutations: bool = False,
) -> str | None:
    if is_gui:
        return (
            f"[RÀ SOÁT GUI BƯỚC {step_idx}/{MAX_STEPS}] Hãy xem lại ảnh chụp màn hình mới nhất, "
            "xác nhận trạng thái giao diện hiện tại và lưu các giá trị quan trọng bằng "
            '`pin_fact(key="gui_state")` trước khi tiếp tục.'
        )
    if has_mutations:
        return None
    if "NO_OUTPUT_DIR" in out_check or "(rỗng)" in out_check:
        return (
            f"[RÀ SOÁT BƯỚC {step_idx}/{MAX_STEPS}] Chưa có tệp đầu ra trong `/app/output/` "
            "và chưa có thao tác ghi dữ liệu thành công. Hãy tổng hợp dữ liệu đã có, "
            "bỏ qua nhánh phụ và chốt phương án hoàn thành trong 15 bước tới."
        )
    return None


def _attach_index_block(messages: list[dict[str, Any]], index_block: str) -> list[dict[str, Any]]:
    """Attach the transient WorkspaceIndex without creating consecutive trailing user messages."""
    if not index_block:
        return list(messages)
    if messages and messages[-1].get("role") == "user":
        last = messages[-1]
        merged = dict(last)
        content = last.get("content")
        if isinstance(content, list):
            merged["content"] = [*content, {"type": "text", "text": index_block}]
        elif isinstance(content, str):
            merged["content"] = f"{content}\n\n{index_block}" if content else index_block
        else:
            merged["content"] = index_block if content is None else f"{content}\n\n{index_block}"
        return [*messages[:-1], merged]
    return [*messages, {"role": "user", "content": index_block}]


@dataclass
class WorkspaceIndex:
    """Zero-token structured memory rendered transiently at the end of each prompt."""

    files: dict[str, str] = field(default_factory=dict)
    overflows: list[str] = field(default_factory=list)
    pin_keys: list[str] = field(default_factory=list)
    mutations: list[str] = field(default_factory=list)
    gui_clicks: list[str] = field(default_factory=list)

    def record_file(self, path: str, note: str) -> None:
        p = path.strip()
        if not p:
            return
        self.files[p] = note
        if len(self.files) > 12:
            oldest = next(iter(self.files))
            self.files.pop(oldest, None)

    def record_overflow(self, path: str, chars: int) -> None:
        entry = f"{path} (~{chars}B)"
        if entry not in self.overflows:
            self.overflows.append(entry)
            if len(self.overflows) > 6:
                self.overflows.pop(0)

    def record_pin_key(self, key: str) -> None:
        k = key.strip().lower() or "(mặc định)"
        if k not in self.pin_keys:
            self.pin_keys.append(k)
            if len(self.pin_keys) > 10:
                self.pin_keys.pop(0)

    def record_mutation(self, step_idx: int, cmd: str, rc: int, output: str | None = None) -> None:
        if rc != 0:
            return
        if output is not None and _is_soft_html_or_api_error(rc, output):
            return
        m = URL_RE.search(cmd)
        label = m.group(0)[:70] if m else re.sub(r"\s+", " ", cmd.strip())[:70]
        entry = f"bước {step_idx}: {label}"
        self.mutations.append(entry)
        if len(self.mutations) > 8:
            self.mutations.pop(0)

    def record_gui_click(self, step_idx: int, args: dict[str, Any]) -> None:
        act = str(args.get("type") or args.get("action") or "")
        if act in ("click", "double_click", "drag", "scroll"):
            x, y = args.get("x", "?"), args.get("y", "?")
            self.gui_clicks.append(f"bước {step_idx}: {act}({x},{y})")
            if len(self.gui_clicks) > 4:
                self.gui_clicks.pop(0)

    def render(self) -> str:
        header = "[CHỈ MỤC HIỆN TẠI — tự động cập nhật]"
        sections: list[tuple[str, list[str], str]] = []
        if self.files:
            sections.append((
                "- Tệp đã tạo/sửa: ",
                [f"{k} ({v})" for k, v in list(self.files.items())[-8:]],
                ", ",
            ))
        if self.overflows:
            sections.append((
                "- Output dài đã lưu (dùng read_file/grep/python3, KHÔNG cat): ",
                list(self.overflows[-4:]),
                ", ",
            ))
        if self.pin_keys:
            sections.append(("- Khóa pin_fact đang giữ: ", list(self.pin_keys), ", "))
        if self.mutations:
            sections.append((
                "- Thao tác ghi đã chạy (không lặp lại): ",
                list(self.mutations[-5:]),
                "; ",
            ))
        if self.gui_clicks:
            sections.append(("- Click GUI gần nhất: ", list(self.gui_clicks[-3:]), "; "))
        if not sections:
            return ""

        def render_lines() -> list[str]:
            lines = [header]
            for prefix, items, sep in sections:
                if items:
                    lines.append(prefix + sep.join(items))
            return lines

        while True:
            text = "\n".join(render_lines())
            if len(text) <= 700:
                return text
            multi = [s for s in sections if len(s[1]) > 1]
            if multi:
                target = max(multi, key=lambda s: len(s[0]) + sum(len(x) for x in s[1]))
                target[1].pop(0)
                continue
            non_empty = [s for s in sections if s[1]]
            if not non_empty:
                return ""
            non_empty[0][1].clear()
            if not any(s[1] for s in sections):
                return ""


def _select_route_v3(
    models: dict[str, str],
    *,
    route_mode: str,
    step_idx: int,
    instruction: str,
    escalate_next: bool,
    consecutive_errors: int,
    saw_image_next: bool,
    last_tool_name: str | None,
    last_tool_args: dict[str, Any] | None,
) -> tuple[str, bool, bool]:
    mode = (route_mode or "balanced").strip().lower()
    if mode == "pro":
        return models["pro"], True, False

    is_complex_task = any(k in instruction.lower() for k in COMPLEX_KEYWORDS_V3)
    if escalate_next or consecutive_errors >= 2 or saw_image_next or (step_idx == 1 and is_complex_task):
        return models["pro"], True, False

    if mode == "balanced" and last_tool_name in ("edit_file", "write_file"):
        lp = str((last_tool_args or {}).get("path", "")).lower()
        if lp.endswith(".py"):
            return models["pro"], True, False

    return models["swift"], False, False


class VNPTBuilderAgentV3(VNPTBuilderAgentV2):
    @staticmethod
    def name() -> str:
        return "vnpt-builder-v3"

    def version(self) -> str:
        return "3.2.1"

    async def _validate_outputs(self, env: BaseEnvironment) -> str:
        """Check JSON/CSV/XLSX in /app/output, including uncached Excel formulas (data_only=True is None)."""
        py = (
            "import csv, json, os\n"
            "root = '/app/output'\n"
            "if not os.path.isdir(root): print('NO_OUTPUT_DIR'); raise SystemExit(0)\n"
            "issues, files = [], []\n"
            "for dp, _, fns in os.walk(root):\n"
            "  for fn in sorted(fns):\n"
            "    p = os.path.join(dp, fn)\n"
            "    sz = os.path.getsize(p)\n"
            "    files.append(f'{p} ({sz}B)')\n"
            "    if p.endswith('.json'):\n"
            "      try: json.load(open(p, encoding='utf-8'))\n"
            "      except Exception as e: issues.append(f'{p}: JSON lỗi ({e})')\n"
            "    elif p.endswith('.csv'):\n"
            "      try:\n"
            "        rows = list(csv.reader(open(p, encoding='utf-8')))\n"
            "        files[-1] += f' rows={len(rows)}'\n"
            "      except Exception as e: issues.append(f'{p}: CSV lỗi ({e})')\n"
            "    elif p.endswith('.xlsx'):\n"
            "      try:\n"
            "        import openpyxl\n"
            "        wb_f = openpyxl.load_workbook(p, read_only=True, data_only=False)\n"
            "        wb_v = openpyxl.load_workbook(p, read_only=True, data_only=True)\n"
            "        info = ', '.join(f'{s}:{wb_f[s].max_row}r' for s in wb_f.sheetnames[:4])\n"
            "        uncached = 0\n"
            "        for s in wb_f.sheetnames[:6]:\n"
            "          ws_f, ws_v = wb_f[s], wb_v[s]\n"
            "          for rf, rv in zip(ws_f.iter_rows(max_row=500, values_only=True), ws_v.iter_rows(max_row=500, values_only=True)):\n"
            "            for cf, cv in zip(rf, rv):\n"
            "              if isinstance(cf, str) and cf.startswith('=') and cv is None:\n"
            "                uncached += 1\n"
            "        wb_f.close(); wb_v.close()\n"
            "        files[-1] += f' sheets=[{info}]'\n"
            "        if uncached:\n"
            "          issues.append(f'{p}: có {uncached} ô công thức chưa có giá trị tính sẵn (cần chạy LibreOffice recalc hoặc ghi số trực tiếp)')\n"
            "      except ImportError: files[-1] += ' (bỏ qua check xlsx: thiếu openpyxl)'\n"
            "      except Exception as e: issues.append(f'{p}: XLSX lỗi ({e})')\n"
            "print('FILES:', ', '.join(files) if files else '(rỗng)')\n"
            "if issues: print('ISSUES:', ' | '.join(issues))\n"
        )
        rc, out, err = await self._exec(env, f"python3 -c {shlex.quote(py)}", timeout_sec=20)
        return out.strip() if rc == 0 else f"check_err: {err or out}"

    async def _edit_file(self, env: BaseEnvironment, path: str, target: str, replacement: str) -> tuple[bool, str]:
        """Apply exact unique search-and-replace inside container safely via uploaded JSON payload."""
        payload_path = "/tmp/.vnpt_edit_payload.json"
        payload = json.dumps({"path": path, "target": target, "replacement": replacement}, ensure_ascii=False)
        await self._upload_text(env, payload_path, payload)
        py = (
            "import json, os, sys\n"
            f"d = json.load(open({payload_path!r}, encoding='utf-8'))\n"
            "p, tgt, rep = d['path'], d['target'], d['replacement']\n"
            "if not os.path.isfile(p):\n"
            "  print(f'ERR:Không tìm thấy tệp {p}'); sys.exit(1)\n"
            "with open(p, 'r', encoding='utf-8', errors='replace', newline='') as f:\n"
            "  txt = f.read()\n"
            "cnt = txt.count(tgt)\n"
            "new_txt = None\n"
            "if cnt == 0:\n"
            "  crlf = txt.count('\\r\\n')\n"
            "  lf_only = txt.count('\\n') - crlf\n"
            "  eol = '\\r\\n' if crlf > 0 and crlf >= lf_only else '\\n'\n"
            "  ntxt = txt.replace('\\r\\n', '\\n')\n"
            "  ntgt = tgt.replace('\\r\\n', '\\n')\n"
            "  ncnt = ntxt.count(ntgt)\n"
            "  if ncnt > 0:\n"
            "    cnt = ncnt\n"
            "    if ncnt == 1:\n"
            "      nrep = rep.replace('\\r\\n', '\\n')\n"
            "      new_txt = ntxt.replace(ntgt, nrep, 1)\n"
            "      if eol == '\\r\\n':\n"
            "        new_txt = new_txt.replace('\\n', '\\r\\n')\n"
            "if cnt == 1 and new_txt is None:\n"
            "  crlf = txt.count('\\r\\n')\n"
            "  lf_only = txt.count('\\n') - crlf\n"
            "  eol = '\\r\\n' if crlf > 0 and crlf >= lf_only else '\\n'\n"
            "  rep_use = rep.replace('\\r\\n', '\\n')\n"
            "  if eol == '\\r\\n':\n"
            "    rep_use = rep_use.replace('\\n', '\\r\\n')\n"
            "  new_txt = txt.replace(tgt, rep_use, 1)\n"
            "if cnt == 0:\n"
            "  print('ERR:Không tìm thấy đoạn target chính xác (kiểm tra thụt lề/xuống dòng).'); sys.exit(1)\n"
            "if cnt > 1:\n"
            "  print(f'ERR:Đoạn target xuất hiện {cnt} lần, hãy gửi kèm thêm dòng xung quanh để khớp đúng 1 lần.'); sys.exit(1)\n"
            "tmp = p + '.vnpt_tmp'\n"
            "try:\n"
            "  with open(tmp, 'w', encoding='utf-8', newline='') as f:\n"
            "    f.write(new_txt)\n"
            "  os.replace(tmp, p)\n"
            "except Exception:\n"
            "  try:\n"
            "    os.remove(tmp)\n"
            "  except OSError:\n"
            "    pass\n"
            "  raise\n"
            "print(f'OK:{p} ({len(txt)} -> {len(new_txt)} chars)')\n"
        )
        rc, out, err = await self._exec(env, f"python3 -c {shlex.quote(py)}", timeout_sec=20)
        if rc != 0:
            return False, (out + err).strip()[:600]
        return True, out.strip()

    async def _call_llm_v3(
        self,
        client: AsyncOpenAI,
        model: str,
        messages: list[dict[str, Any]],
        *,
        use_pro_effort: bool = False,
        force_tool: bool = False,
        pinned_indices: set[int] | None = None,
    ) -> Any:
        kwargs: dict[str, Any] = {
            "model": model,
            "messages": messages,
            "tools": TOOL_SCHEMAS_V3,
            "tool_choice": "required" if force_tool else "auto",
            "temperature": 0,
            "stream": False,
            "max_tokens": 8192 if use_pro_effort else 4096,
            "parallel_tool_calls": False,
        }
        if use_pro_effort and "pro" in model.lower():
            kwargs["reasoning_effort"] = "medium"

        last_exc: Exception | None = None
        max_attempts = len(RATE_LIMIT_BACKOFF_SEC) + 1
        for attempt in range(max_attempts):
            try:
                return await client.chat.completions.create(**kwargs)
            except BadRequestError as e:
                msg = str(e).lower()
                if ("context" in msg or "token" in msg or "length" in msg) and attempt < 2:
                    _compact_messages(messages, aggressive=True, pinned_indices=pinned_indices)
                    last_exc = e
                    continue
                raise
            except (RateLimitError, InternalServerError, APIConnectionError) as e:
                last_exc = e
                if isinstance(e, InternalServerError) and "cannot identify image" in str(e).lower():
                    _strip_last_image(messages)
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

    async def run(self, instruction: str, environment: BaseEnvironment, context: AgentContext) -> None:
        base_url = self.model_connection.resolved_base_url
        api_key = self.model_connection.api_key
        models = _pick_models(os.environ.get("VNPTAI_MODELS"), self.model_connection.model_id)
        route_mode = os.environ.get("VNPT_ROUTE_MODE", "pro").strip().lower()

        client = AsyncOpenAI(base_url=base_url, api_key=api_key, timeout=120.0, max_retries=1)
        traj = TrajectoryWriter(self.logs_dir, self.name(), self.version(), models["pro" if route_mode == "pro" else "swift"])

        t0 = time.monotonic()
        initial_hashes = await self._snapshot_hashes(environment)
        _, ls_out, _ = await self._exec(
            environment,
            "ls -la /app && ls -la /app/files 2>/dev/null || true",
            timeout_sec=15,
        )

        user_intro = (
            f"### Nhiệm vụ:\n{instruction}\n\n"
            f"### Trạng thái ban đầu `/app`:\n```\n{_truncate(ls_out.strip(), 2500)}\n```\n"
            "Đọc kỹ quy chế và ghim các ràng buộc quan trọng bằng `pin_fact` trước khi thực thi."
        )
        messages: list[dict[str, Any]] = [
            {"role": "system", "content": SYSTEM_PROMPT_V3},
            {"role": "user", "content": user_intro},
        ]
        pinned_indices: set[int] = set()
        immutable_indices: set[int] = set()
        noise_indices: set[int] = set()
        pinned_facts: list[str] = []
        pinned_key_to_idx: dict[str, int] = {}
        ws_index = WorkspaceIndex()
        traj.add_step(source="user", message=instruction)

        cmd_counter = 0
        consecutive_errors = 0
        recent_sigs: list[str] = []
        recent_err_outs: list[str] = []
        last_gui_sig: str | None = None
        last_gui_img_sig: str | None = None
        gui_stuck_count = 0
        escalate_next = False
        saw_image_next = False
        pro_cooldown = 0
        finish_audit_used = False
        step_warn_sent = False
        finalize_mode_sent = False
        failed_pdf_paths: set[str] = set()
        global_pdf_tripped = False
        completed_mutation_fps: set[str] = set()
        uncertain_mutation_fps: set[str] = set()
        last_tool_name: str | None = None
        last_tool_args: dict[str, Any] | None = None
        total_in = 0
        total_out = 0

        try:
            for step_idx in range(1, MAX_STEPS + 1):
                elapsed = time.monotonic() - t0
                if elapsed > TASK_SOFT_BUDGET_SEC:
                    traj.add_step(source="system", message="Đạt ngưỡng thời gian mềm (540s), dừng an toàn.")
                    break

                finalize_mode = elapsed >= FINALIZE_RESERVE_SEC or step_idx >= FINALIZE_STEP_AT
                if finalize_mode and not finalize_mode_sent:
                    finalize_mode_sent = True
                    messages.append({
                        "role": "user",
                        "content": (
                            f"[VÙNG CHỐT KẾT QUẢ — {int(elapsed)}s/{TASK_SOFT_BUDGET_SEC}s, bước {step_idx}/{MAX_STEPS}] "
                            "Không chạy thêm lệnh khám phá hoặc sửa dài. Chỉ kiểm tra nhẹ (<=10s) nếu thật sự cần rồi gọi `finish` ngay."
                        ),
                    })

                # Adaptive mid-task checkpoints (step 25 and step 40)
                if step_idx in CHECKPOINT_STEPS:
                    if ws_index.gui_clicks:
                        cp_prompt = _checkpoint_prompt(
                            step_idx,
                            is_gui=True,
                            has_mutations=bool(ws_index.mutations),
                        )
                        if cp_prompt:
                            messages.append({"role": "user", "content": cp_prompt})
                    elif not ws_index.mutations:
                        out_check = await self._validate_outputs(environment)
                        cp_prompt = _checkpoint_prompt(
                            step_idx,
                            is_gui=False,
                            out_check=out_check,
                            has_mutations=False,
                        )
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

                _compact_messages(
                    messages,
                    aggressive=False,
                    pinned_indices=pinned_indices,
                    immutable_indices=immutable_indices,
                    noise_indices=noise_indices,
                    keep_images=1,
                )
                if _estimate_chars(messages) > MAX_HISTORY_CHARS:
                    _compact_messages(
                        messages,
                        aggressive=True,
                        pinned_indices=pinned_indices,
                        immutable_indices=immutable_indices,
                        noise_indices=noise_indices,
                        keep_images=1,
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
                )
                escalate_next = False
                saw_image_next = False
                if pro_cooldown > 0:
                    pro_cooldown -= 1

                # Transient Workspace Ref Index (never appended permanently to history)
                idx_block = ws_index.render()
                send_messages = _attach_index_block(messages, idx_block)

                resp = await self._call_llm_v3(
                    client,
                    active_model,
                    send_messages,
                    use_pro_effort=use_pro_effort,
                    force_tool=force_tool,
                    pinned_indices=pinned_indices,
                )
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
                        "content": "Hãy gọi đúng một công cụ (ví dụ `run_bash`, `read_file`, `edit_file`, `view_image`, hoặc `finish`).",
                    })
                    continue

                traj_tcs: list[dict[str, Any]] = []
                traj_obs: list[dict[str, Any]] = []
                pending_images: list[tuple[str, str]] = []
                should_finish = False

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

                    if _is_truncated_v3(finish_reason, fn_name, args):
                        tool_text = (
                            f"OUTPUT BỊ CẮT CỤT (finish_reason={finish_reason}) hoặc thiếu tham số bắt buộc ở `{fn_name}`. "
                            "KHÔNG viết comment suy luận dài trong code. Dùng `edit_file` nếu chỉ cần sửa một đoạn ngắn."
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

                    call_sig = f"{fn_name}:{json.dumps(args, sort_keys=True, ensure_ascii=False)}"
                    recent_sigs.append(call_sig)
                    if len(recent_sigs) > 10:
                        recent_sigs.pop(0)
                    if fn_name not in ("gui_desktop", "x11_gui", "finish") and recent_sigs.count(call_sig) >= 3:
                        tool_text = (
                            f"CHẶN LẶP LỆNH: `{fn_name}` với tham số giống hệt đã gọi >=3 lần. "
                            "KHÔNG lặp lại (tránh gửi trùng POST/thư). Kiểm tra trạng thái thật hoặc đổi cách tiếp cận."
                        )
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
                        raw_fact = str(args.get("fact", "")).strip()
                        fact = raw_fact[:PIN_FACT_MAX_CHARS]
                        pkey = str(args.get("key", "") or "").strip().lower()
                        if fact:
                            if pkey and pkey in pinned_key_to_idx:
                                old_idx = pinned_key_to_idx[pkey]
                                immutable_indices.discard(old_idx)
                                noise_indices.add(old_idx)
                                if 0 <= old_idx < len(messages):
                                    messages[old_idx]["content"] = f"[pin_fact cũ cho key='{pkey}' đã được thay thế]"
                            pinned_facts.append(fact)
                            ws_index.record_pin_key(pkey)
                            immutable_this = True
                        key_note = f" (key='{pkey}')" if pkey else ""
                        trunc_note = (
                            f"\nLƯU Ý: nội dung dài hơn {PIN_FACT_MAX_CHARS} ký tự nên đã bị cắt ({len(raw_fact)} -> {PIN_FACT_MAX_CHARS}). "
                            "Hãy tách thành nhiều lần gọi `pin_fact` với `key` khác nhau nếu cần giữ đầy đủ."
                            if len(raw_fact) > PIN_FACT_MAX_CHARS
                            else ""
                        )
                        tool_text = f"Đã ghim quy tắc #{len(pinned_facts)}{key_note}: {fact}{trunc_note}"
                        consecutive_errors = 0

                    elif fn_name == "run_bash":
                        cmd_counter += 1
                        cmd = str(args.get("command", ""))
                        if OVERFLOW_CAT_RE.search(cmd):
                            tool_text = (
                                "CHẶN LẶP `cat /tmp/cmd_out_*.txt`: hãy dùng `read_file` với `start_line`/`max_lines`, "
                                "hoặc `grep`/`head`/`tail`/`python3` lọc đúng dòng cần thiết."
                            )
                            consecutive_errors += 1
                            noise_this = True
                        elif _should_block_pdf_retry(cmd, failed_pdf_paths, global_pdf_tripped):
                            tool_text = (
                                "CHẶN CỨNG THỬ LẠI PDF BỊ TREO: tệp PDF này đã từng quá giờ (`rc=124`). "
                                "KHÔNG gọi lại `pdftotext`/`pypdf`/`pdfplumber`. Hãy dùng `ls -lh` kiểm tra kích thước "
                                "hoặc `pdftoppm -f 1 -l 3 -r 100` + `view_image`, hoặc bỏ qua để tiếp tục."
                            )
                            consecutive_errors += 1
                            noise_this = True
                        elif (mut_fp := _mutation_fingerprint(cmd)) and mut_fp in completed_mutation_fps:
                            tool_text = (
                                "CHẶN GỬI TRÙNG THAO TÁC GHI: lệnh này trùng phương thức/URL/dữ liệu với một thao tác "
                                "đã thực hiện thành công trước đó. Kiểm tra trạng thái bằng GET nếu cần xác nhận."
                            )
                            consecutive_errors += 1
                            noise_this = True
                        elif mut_fp and mut_fp in uncertain_mutation_fps:
                            tool_text = (
                                "CHẶN GỬI LẠI SAU TIMEOUT: thao tác ghi này trước đó bị quá giờ (`rc=124`), "
                                "có thể máy chủ ĐÃ xử lý xong. HÃY chạy lệnh `GET` kiểm tra trạng thái trước khi gửi lại."
                            )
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
                                if "/tmp/cmd_out_" in cmd:
                                    combined = _truncate(combined) + "\n(KHÔNG `cat` file overflow; dùng `read_file`/`grep`/`python3`.)"
                                else:
                                    overflow_path = f"/tmp/cmd_out_{cmd_counter}.txt"
                                    await self._upload_text(environment, overflow_path, combined[:200000])
                                    ws_index.record_overflow(overflow_path, len(combined))
                                    combined = _truncate(combined) + f"\n(Bản đầy đủ đã lưu tại {overflow_path} — dùng `read_file`/`grep`/`python3`, KHÔNG `cat`.)"
                            tool_text = f"exit_code={rc}\n{combined.strip() or '(empty output)'}"
                            soft_api_err = _is_soft_html_or_api_error(rc, combined)
                            cmd_l = cmd.lower()
                            tool_text += _timeout_hint(cmd_l, rc)
                            if any(kw in cmd_l for kw in MUTATION_KEYWORDS) and rc == 0 and not soft_api_err:
                                ws_index.record_mutation(step_idx, cmd, rc, combined)
                                if mut_fp:
                                    completed_mutation_fps.add(mut_fp)
                                    uncertain_mutation_fps.discard(mut_fp)
                            elif mut_fp and rc == 124:
                                uncertain_mutation_fps.add(mut_fp)
                            elif rc == 0 and "curl" in cmd_l and not mut_fp and uncertain_mutation_fps:
                                uncertain_mutation_fps.clear()
                            if rc != 0 or soft_api_err:
                                consecutive_errors += 1
                                err_sig = re.sub(r"\s+", " ", combined.strip())[:160]
                                recent_err_outs.append(err_sig)
                                if len(recent_err_outs) > 6:
                                    recent_err_outs.pop(0)
                                if recent_err_outs.count(err_sig) >= 3:
                                    tool_text += (
                                        "\nCẢNH BÁO LẶP LỖI: cùng một lỗi đã lặp >=3 lần (dù đổi tham số). "
                                        "DỪNG đoán mò endpoint/method/payload; hãy kiểm tra HTML/form/API thật hoặc đổi hướng."
                                    )
                                    escalate_next = True
                                    pro_cooldown = 1
                                    noise_this = True
                            else:
                                consecutive_errors = 0
                                recent_err_outs.clear()
                            if rc != 0 or soft_api_err or cmd_l.lstrip().startswith(NOISE_CMD_PREFIXES):
                                noise_this = True
                            elif any(kw in cmd_l for kw in ("pdftotext", "pypdf", "pdfplumber", "quy_che", "quy_uoc", "mau_nhap")):
                                pin_this = True
                            elif any(kw in cmd_l for kw in MUTATION_KEYWORDS) or any(kw in cmd_l for kw in SCHEMA_CMD_KEYWORDS):
                                pin_this = True

                    elif fn_name == "read_file":
                        p = str(args.get("path", ""))
                        p_l = p.lower()
                        if p_l.endswith(".pdf"):
                            tool_text = (
                                f"{p} là tệp PDF. Hãy chạy `pdftotext -layout {shlex.quote(p)} -` trong `run_bash` trước; "
                                "chỉ dùng `pdftoppm` + `view_image` nếu text trích ra rỗng hoặc lỗi font."
                            )
                            consecutive_errors += 1
                        elif p_l.endswith(BINARY_IMAGE_EXTS):
                            tool_text = f"{p} là tệp ảnh nhị phân, KHÔNG đọc bằng `read_file`. Hãy gọi `view_image` với `path={p}`."
                            consecutive_errors += 1
                            noise_this = True
                        elif p_l.endswith(BINARY_SHEET_EXTS):
                            tool_text = f"{p} là tệp Excel nhị phân, KHÔNG đọc bằng `read_file`. Hãy dùng `python3` + `openpyxl`."
                            consecutive_errors += 1
                            noise_this = True
                        else:
                            sline = max(1, _safe_int(args.get("start_line"), 1))
                            mlines = max(1, min(_safe_int(args.get("max_lines"), 200), 500))
                            py = (
                                f"p={p!r}; s={sline}; m={mlines}\n"
                                "with open(p,'r',encoding='utf-8',errors='replace') as f: lines=f.readlines()\n"
                                "end=min(len(lines), s-1+m)\n"
                                "print(f'TOTAL_LINES={len(lines)} SHOWING={s}-{end}')\n"
                                "for i in range(s-1, end): print(f'{i+1}: {lines[i]}', end='')\n"
                            )
                            rc, out, err = await self._exec(environment, f"python3 -c {shlex.quote(py)}", timeout_sec=20)
                            tool_text = _truncate(out if rc == 0 else f"Lỗi đọc tệp (rc={rc}): {err or out}")
                            consecutive_errors = consecutive_errors + 1 if rc != 0 else 0
                            if any(kw in p_l for kw in POLICY_KEYWORDS):
                                pin_this = True

                    elif fn_name == "write_file":
                        p = str(args.get("path", ""))
                        content = str(args.get("content", ""))
                        try:
                            await self._upload_text(environment, p, content)
                            nbytes = len(content.encode("utf-8"))
                            ws_index.record_file(p, f"{nbytes}B, bước {step_idx}")
                            tool_text = f"WROTE {p} {nbytes}B"
                            consecutive_errors = 0
                        except Exception as we:
                            tool_text = f"Lỗi ghi tệp {p}: {we}"
                            consecutive_errors += 1

                    elif fn_name == "edit_file":
                        p = str(args.get("path", ""))
                        tgt = str(args.get("target", ""))
                        rep = str(args.get("replacement", ""))
                        ok, info = await self._edit_file(environment, p, tgt, rep)
                        if ok:
                            ws_index.record_file(p, f"đã sửa bước {step_idx}")
                            tool_text = f"EDITED {info}"
                            consecutive_errors = 0
                        else:
                            tool_text = f"Lỗi edit_file {p}: {info}"
                            consecutive_errors += 1
                            noise_this = True

                    elif fn_name == "view_image":
                        p = str(args.get("path", ""))
                        md = int(args.get("max_dim", 1280))
                        data_url, info = await self._read_image_data_url(environment, p, max_dim=md)
                        tool_text = info
                        if data_url:
                            pending_images.append((p, data_url))
                            saw_image_next = True
                            consecutive_errors = 0
                        else:
                            consecutive_errors += 1

                    elif fn_name == "gui_desktop":
                        ws_index.record_gui_click(step_idx, args)
                        rem_gui = max(5.0, TASK_SOFT_BUDGET_SEC - (time.monotonic() - t0))
                        cap_gui = min(15.0 if finalize_mode else 45.0, rem_gui)
                        try:
                            tool_text, data_url = await asyncio.wait_for(
                                self._run_gui_desktop(environment, args),
                                timeout=cap_gui,
                            )
                        except asyncio.TimeoutError:
                            tool_text, data_url = f"gui_desktop lỗi (rc=124): Quá thời gian chờ ({int(cap_gui)}s)", None
                        if data_url:
                            pending_images.append(("gui_desktop_screenshot", data_url))
                            saw_image_next = True
                            consecutive_errors = 0
                            img_sig = f"{len(data_url)}:{data_url[-64:]}"
                            if call_sig == last_gui_sig and img_sig == last_gui_img_sig:
                                gui_stuck_count += 1
                                if gui_stuck_count >= 2:
                                    tool_text += "\nCẢNH BÁO: Màn hình KHÔNG ĐỔI sau khi lặp cùng thao tác GUI."
                                    escalate_next = True
                            else:
                                gui_stuck_count = 0
                            last_gui_sig, last_gui_img_sig = call_sig, img_sig
                        else:
                            consecutive_errors += 1

                    elif fn_name == "x11_gui":
                        ws_index.record_gui_click(step_idx, args)
                        rem_x11 = max(5.0, TASK_SOFT_BUDGET_SEC - (time.monotonic() - t0))
                        cap_x11 = min(15.0 if finalize_mode else 30.0, rem_x11)
                        try:
                            tool_text, data_url = await asyncio.wait_for(
                                self._run_x11_gui(environment, args),
                                timeout=cap_x11,
                            )
                        except asyncio.TimeoutError:
                            tool_text, data_url = f"x11_gui lỗi (rc=124): Quá thời gian chờ ({int(cap_x11)}s)", None
                        if data_url:
                            pending_images.append(("x11_screenshot", data_url))
                            saw_image_next = True
                            consecutive_errors = 0
                            img_sig = f"{len(data_url)}:{data_url[-64:]}"
                            if call_sig == last_gui_sig and img_sig == last_gui_img_sig:
                                gui_stuck_count += 1
                                if gui_stuck_count >= 2:
                                    tool_text += "\nCẢNH BÁO: Màn hình X11 KHÔNG ĐỔI sau khi lặp cùng thao tác."
                                    escalate_next = True
                            else:
                                gui_stuck_count = 0
                            last_gui_sig, last_gui_img_sig = call_sig, img_sig
                        else:
                            consecutive_errors += 1

                    elif fn_name == "escalate_reasoning":
                        escalate_next = True
                        tool_text = f"Đã chuyển bước tiếp theo sang `{models['pro']}` (`reasoning_effort=medium`). Lý do: {args.get('reason', '')}"

                    elif fn_name == "finish":
                        summary = str(args.get("summary", ""))
                        if not finish_audit_used:
                            finish_audit_used = True
                            now_hashes = await self._snapshot_hashes(environment)
                            changed = [k for k, v in initial_hashes.items() if now_hashes.get(k) != v]
                            out_check = await self._validate_outputs(environment)
                            remaining = TASK_SOFT_BUDGET_SEC - (time.monotonic() - t0)
                            if changed or "ISSUES:" in out_check:
                                tool_text = (
                                    f"CẢNH BÁO TỰ KIỂM TRA TRƯỚC KHI FINISH:\n"
                                    f"- Tệp gốc bị đổi/xóa: {changed[:10] if changed else 'không'}\n"
                                    f"- Kiểm tra `/app/output`: {out_check}\n"
                                    "Hãy khắc phục trước khi gọi `finish` lần nữa."
                                )
                                escalate_next = True
                            elif active_model != models["pro"] and step_idx <= MAX_STEPS - 8 and remaining >= 75:
                                tool_text = (
                                    f"Kiểm tra tệp ĐẠT ({out_check}). Chuyển sang `v-pro` rà soát lần cuối trước khi chốt."
                                )
                                escalate_next = True
                                pro_cooldown = 2
                            else:
                                tool_text = f"Tự kiểm tra ĐẠT (dữ liệu gốc nguyên vẹn). {out_check}. Kết thúc: {summary}"
                                should_finish = True
                        else:
                            tool_text = f"Đã chấp nhận kết thúc: {summary}"
                            should_finish = True
                    else:
                        tool_text = f"Công cụ không hợp lệ: {fn_name}"
                        consecutive_errors += 1

                    traj_obs.append({"content": _truncate(tool_text, 1200)})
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

                for label, data_url in pending_images:
                    messages.append({
                        "role": "user",
                        "content": [
                            {"type": "text", "text": f"Ảnh từ `{label}`:"},
                            {"type": "image_url", "image_url": {"url": data_url}},
                        ],
                    })

                if should_finish:
                    break
        finally:
            await client.close()
            context.n_input_tokens = total_in
            context.n_output_tokens = total_out
            traj.flush()
