"""VNPT AI Hackathon 2026 Track 2 unified harness (BaseAgent + AsyncOpenAI).

Consolidated single unversioned module containing:
- Unified smart `read_file` for text/JSON/CSV/XML, .docx, .xlsx/.xls, .pdf (auto OCR fallback), and images
- Reusable `/tmp/vnpt_kit.py` toolkit (0 extra LLM tokens)
- WorkspaceIndex, `edit_file`, protected-dir & idempotency guards, PDF timeout circuit breaker
- 4-layer context compaction, `pin_fact`, adaptive reasoning effort, `parallel_tool_calls=True`
- Resource-aware background jobs (`start_job`, `check_jobs`, `kill_job`) and `run_parallel`
- 2-tier LLM timeout fallback (v-pro -> v-swift -> v-flash) and exact `gui.local:8000` schema mapping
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
import tempfile
import time
import uuid
from dataclasses import dataclass, field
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

from .helpers import (
    VNPT_KIT_PY,
    build_docx_inspect_py,
    build_excel_inspect_py,
    build_text_query_py,
    build_text_read_py,
    can_spawn_job,
    format_job_notifications,
    parse_resource_probe,
)
from .tools import SYSTEM_PROMPT, TOOL_SCHEMAS
from .trajectory import TrajectoryWriter

TOOL_SCHEMAS_V4 = TOOL_SCHEMAS
SYSTEM_PROMPT_V4 = SYSTEM_PROMPT
TOOL_SCHEMAS_V3 = TOOL_SCHEMAS
SYSTEM_PROMPT_V3 = SYSTEM_PROMPT


# --- Core layer (compaction, routing, guards) ---
MAX_TOOL_OUT_CHARS = 8000
MAX_STEPS = 64
TASK_SOFT_BUDGET_SEC = 540
MAX_HISTORY_CHARS = 20000
STEP_WARN_AT = MAX_STEPS - 10
RATE_LIMIT_BACKOFF_SEC = (3.0, 6.0, 12.0, 20.0, 30.0)
POLICY_KEYWORDS = ("quy_che", "quy_uoc", "huong_dan", "phu_luc", "dieu_chinh", "yeu_cau", "mau_nhap", ".pdf")
MUTATION_KEYWORDS = (
    "-x post", "-x put", "-x delete", "-x patch",
    "requests.post", "requests.put", "requests.delete", "requests.patch",
    "method='post'", 'method="post"', "method='put'", 'method="put"',
    "method='delete'", 'method="delete"', "method='patch'", 'method="patch"',
    "urllib.request.request",
)
BINARY_IMAGE_EXTS = (".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp")
BINARY_SHEET_EXTS = (".xlsx", ".xls")
SCHEMA_CMD_KEYWORDS = ("columns", "sheetnames", "total_lines", "chênh lệch", "encoding", "tcvn", "vni", "<form", "csrf")
PIN_FACT_MAX_CHARS = 1200
NOISE_CMD_PREFIXES = ("ls ", "ls\n", "wc ", "which ", "pwd", "file ", "stat ")
REQUIRED_TOOL_ARGS = {
    "run_bash": "command",
    "read_file": "path",
    "write_file": "path",
    "view_image": "path",
    "pin_fact": "fact",
}
PROTECTED_DIRS = ("/app/files", "/app/du_lieu_cu", "/app/backup")
OVERFLOW_CAT_RE = re.compile(r"\bcat\s+(/tmp/cmd_out_\d+\.txt)")
API_ERR_OUT_RE = re.compile(r'("error"\s*:|"errors"\s*:|không có thao tác|method not allowed|404 not found|401 unauthorized|403 forbidden|invalid_action)', re.IGNORECASE)


def _is_soft_api_error(rc: int, text: str) -> bool:
    if rc != 0:
        return False
    s = text.strip()
    return 0 < len(s) <= 800 and bool(API_ERR_OUT_RE.search(s))


def _truncate(text: str, limit: int = MAX_TOOL_OUT_CHARS) -> str:
    if len(text) <= limit:
        return text
    head = limit // 2
    tail = limit - head - 140
    return f"{text[:head]}\n... [truncated {len(text) - limit} chars] ...\n{text[-tail:]}"


def _pick_models(raw: str | None, fallback: str | None) -> dict[str, str]:
    items = [m.strip() for m in (raw or "").split(",") if m.strip()]
    if not items and fallback:
        items = [fallback.split("/", 1)[-1] if fallback.startswith("openai/") else fallback]
    if not items:
        raise RuntimeError("No VNPTAI_MODELS configured in environment.")
    first = items[0]
    return {
        "flash": next((m for m in items if "flash" in m.lower()), first),
        "swift": next((m for m in items if "swift" in m.lower()), first),
        "pro": next((m for m in items if "pro" in m.lower()), first),
    }


def _estimate_chars(messages: list[dict[str, Any]]) -> int:
    total = 0
    for msg in messages:
        content = msg.get("content")
        if isinstance(content, str):
            total += len(content)
        elif isinstance(content, list):
            for part in content:
                if part.get("type") == "text":
                    total += len(part.get("text") or "")
                elif part.get("type") == "image_url":
                    total += 6000
        if msg.get("tool_calls"):
            total += len(json.dumps(msg["tool_calls"], ensure_ascii=False))
    return total


IMPORTANT_LINE_RE = re.compile(
    r"(hiệu lực|áp dụng|loại trừ|ngoại lệ|không tính|đã hủy|hoàn tiền|chiết khấu|giảm giá|"
    r"lưu ý|tổng\b|kết quả|thành công|thất bại|lỗi|error|\b\d{1,2}/\d{1,2}/\d{2,4}\b|\d+%|"
    r"http/\d|status|csrf|<form|<input|/api/|m=\w+|"
    r"total_lines=|sheet|header|columns|encoding|bảng mã|tcvn|vni|cp1258|"
    r"chênh lệch|phụ cấp|khấu trừ|thuế|bảo hiểm|làm thêm|thực lĩnh|thử việc|"
    r"\b(?:nv|px|pn|kk|dh|pc|pt|hd)[-_]?\d+)",
    re.IGNORECASE,
)


def _head_tail(text: str, cap: int, head_ratio: float = 0.45) -> str:
    if len(text) <= cap:
        return text
    marker_len = 36
    usable = max(40, cap - marker_len)
    head_len = max(16, int(usable * head_ratio))
    tail_len = max(16, usable - head_len)
    omitted = len(text) - head_len - tail_len
    if omitted <= 0:
        return text
    return f"{text[:head_len]}\n... [đã bỏ {omitted} ký tự] ...\n{text[-tail_len:]}"


def _compact_tool_output(content: str, cap: int, tier: str) -> str:
    """Compact old tool output without losing error lines, totals, or rule clauses."""
    if len(content) <= cap:
        return content
    if tier == "noise":
        lines = content.splitlines()
        first = lines[0][:80] if lines and lines[0].startswith("exit_code=") else ""
        if first:
            tail_budget = max(40, cap - len(first) - 32)
            tail = content[-tail_budget:]
            omitted = len(content) - len(first) - len(tail)
            if omitted > 0:
                return f"{first}\n... [đã bỏ {omitted} ký tự] ...\n{tail}"
        return _head_tail(content, cap, head_ratio=0.15)
    if tier == "pinned":
        head_budget = int(cap * 0.25)
        tail_budget = int(cap * 0.35)
        mid_budget = max(0, cap - head_budget - tail_budget - 60)
        head = content[:head_budget]
        tail = content[-tail_budget:]
        middle = content[head_budget: max(head_budget, len(content) - tail_budget)]
        matches: list[str] = []
        for raw_ln in middle.splitlines():
            ln = raw_ln.strip()
            if ln and IMPORTANT_LINE_RE.search(ln):
                matches.append(ln)
        if matches:
            # Sample from both early-middle and late-middle so later clauses aren't starved
            picked_head: list[str] = []
            picked_tail: list[str] = []
            head_cap = mid_budget // 2
            tail_cap = mid_budget - head_cap
            uh = 0
            ut = 0
            i, j = 0, len(matches) - 1
            while i <= j and (uh + len(matches[i]) + 1 <= head_cap or ut + len(matches[j]) + 1 <= tail_cap):
                advanced = False
                if i <= j and uh + len(matches[i]) + 1 <= head_cap:
                    picked_head.append(matches[i])
                    uh += len(matches[i]) + 1
                    i += 1
                    advanced = True
                if i <= j and ut + len(matches[j]) + 1 <= tail_cap:
                    picked_tail.append(matches[j])
                    ut += len(matches[j]) + 1
                    j -= 1
                    advanced = True
                if not advanced:
                    break
            picked = picked_head + list(reversed(picked_tail))
            if picked:
                mid_block = "\n".join(picked)
                return f"{head}\n... [các dòng quan trọng ở giữa] ...\n{mid_block}\n... [phần cuối] ...\n{tail}"
        return _head_tail(content, cap, head_ratio=0.4)
    return _head_tail(content, cap, head_ratio=0.45)


def _shrink_tool_call_args(raw_args: str, cap: int = 280) -> str:
    """Keep valid JSON while shrinking huge historical assistant script/file payloads."""
    if len(raw_args) <= cap + 80:
        return raw_args
    try:
        parsed = json.loads(raw_args)
    except (ValueError, TypeError):
        return _head_tail(raw_args, cap, head_ratio=0.35)
    if not isinstance(parsed, dict):
        return raw_args
    slim: dict[str, Any] = {}
    for k, v in parsed.items():
        if isinstance(v, str) and len(v) > cap:
            slim[k] = _head_tail(v, cap, head_ratio=0.35)
        else:
            slim[k] = v
    return json.dumps(slim, ensure_ascii=False)


def _compact_messages(
    messages: list[dict[str, Any]],
    *,
    aggressive: bool = False,
    pinned_indices: set[int] | None = None,
    immutable_indices: set[int] | None = None,
    noise_indices: set[int] | None = None,
    keep_images: int = 1,
) -> None:
    """4-tier deterministic compaction (0 extra tokens):
    - Tier 0 (immutable_indices): active pin_fact entries -> never shrunk unless extreme (>2000 chars).
    - Tier 1 (pinned_indices): policy/PDF/schema & completed write/POST calls -> gentle cap (1200 / 500).
    - Tier 2 (recent window): last 5 (normal) or 4 (aggressive) messages kept verbatim;
      images strictly capped to `keep_images` newest across the entire history.
    - Tier 3 (noise_indices): failed/truncated/recon commands -> aggressively shrunk to 180 chars.
    - Old assistant tool_calls (long inline Python/file bodies) are slimmed to valid compact JSON.
    """
    pinned = pinned_indices or set()
    immutable = immutable_indices or set()
    noise = noise_indices or set()

    # Always keep only the newest `keep_images` image_url parts across history (even outside cutoff)
    image_positions: list[int] = []
    for idx, msg in enumerate(messages):
        content = msg.get("content")
        if msg.get("role") == "user" and isinstance(content, list):
            if any(part.get("type") == "image_url" for part in content):
                image_positions.append(idx)
    stale_image_idxs = set(image_positions[:-keep_images]) if keep_images > 0 else set(image_positions)
    for idx in stale_image_idxs:
        content = messages[idx]["content"]
        messages[idx]["content"] = [
            {"type": "text", "text": "[ảnh cũ đã rút gọn để tiết kiệm ngữ cảnh]"}
            if part.get("type") == "image_url"
            else part
            for part in content
        ]

    keep_recent = 3 if aggressive else 5
    cutoff = max(2, len(messages) - keep_recent)
    arg_cap = 200 if aggressive else 400
    for idx in range(2, cutoff):
        if idx in immutable:
            msg = messages[idx]
            content = msg.get("content")
            if msg.get("role") == "tool" and isinstance(content, str) and len(content) > 2000:
                msg["content"] = content[:2000] + f"\n... [output cũ đã nén, gốc {len(content)} ký tự]"
            continue
        msg = messages[idx]
        role = msg.get("role")
        if role == "assistant":
            tcs = msg.get("tool_calls")
            if isinstance(tcs, list):
                for tc in tcs:
                    fn = tc.get("function")
                    if isinstance(fn, dict) and isinstance(fn.get("arguments"), str):
                        fn["arguments"] = _shrink_tool_call_args(fn["arguments"], cap=arg_cap)
            content = msg.get("content")
            if isinstance(content, str) and len(content) > 300:
                msg["content"] = _head_tail(content, 300, head_ratio=0.45)
        elif role == "tool" and isinstance(msg.get("content"), str):
            content = msg["content"]
            if idx in noise:
                cap, tier = 240, "noise"
            elif idx in pinned:
                cap, tier = (1200 if aggressive else 1800), "pinned"
            else:
                cap, tier = (260 if aggressive else 480), "normal"
            if len(content) > cap:
                msg["content"] = _compact_tool_output(content, cap, tier)


def _build_windowed_messages(
    messages: list[dict[str, Any]],
    *,
    immutable_indices: set[int],
    pinned_indices: set[int],
    max_messages: int = 18,
    keep_recent_turns: int = 5,
    max_pinned_tool_msgs: int = 4,
) -> list[dict[str, Any]]:
    """Build a bounded-size view of `messages` keeping tool_call/tool pairs intact.

    Never mutates `messages`, so index sets stay valid across steps.
    """
    n = len(messages)
    if n <= max_messages:
        return messages

    groups: list[list[int]] = []
    i = 0
    while i < n:
        msg = messages[i]
        if msg.get("role") == "assistant" and msg.get("tool_calls"):
            grp = [i]
            j = i + 1
            while j < n and messages[j].get("role") == "tool":
                grp.append(j)
                j += 1
            groups.append(grp)
            i = j
        else:
            groups.append([i])
            i += 1

    keep_group_idxs: set[int] = set()
    for gi, grp in enumerate(groups):
        if any(idx < 2 for idx in grp):
            keep_group_idxs.add(gi)
    for gi in range(max(0, len(groups) - keep_recent_turns), len(groups)):
        keep_group_idxs.add(gi)
    for gi, grp in enumerate(groups):
        if any(idx in immutable_indices for idx in grp):
            keep_group_idxs.add(gi)
    pinned_kept = 0
    for gi in range(len(groups) - 1, -1, -1):
        if gi in keep_group_idxs:
            continue
        if any(idx in pinned_indices for idx in groups[gi]):
            keep_group_idxs.add(gi)
            pinned_kept += 1
            if pinned_kept >= max_pinned_tool_msgs:
                break

    out: list[dict[str, Any]] = []
    dropped = 0
    for gi, grp in enumerate(groups):
        if gi in keep_group_idxs:
            for idx in grp:
                out.append(messages[idx])
        else:
            dropped += len(grp)
    if dropped > 0 and len(out) >= 2:
        marker = {
            "role": "user",
            "content": f"[Đã rút gọn {dropped} tin nhắn cũ để giữ ngữ cảnh gọn dưới 12K token; quy tắc đã ghim và chỉ mục tệp vẫn giữ nguyên.]",
        }
        out.insert(2, marker)
    return out


def _strip_last_image(messages: list[dict[str, Any]]) -> bool:
    for msg in reversed(messages):
        content = msg.get("content")
        if isinstance(content, list) and any(pt.get("type") == "image_url" for pt in content):
            msg["content"] = [
                {"type": "text", "text": "[ảnh lỗi đã tự loại bỏ để tiếp tục]"}
                if pt.get("type") == "image_url"
                else pt
                for pt in content
            ]
            return True
    return False


def _detect_image_mime(raw: bytes) -> str | None:
    if raw.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if raw.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if raw.startswith(b"RIFF") and len(raw) >= 12 and raw[8:12] == b"WEBP":
        return "image/webp"
    if raw.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    return None


def _is_truncated_tool_call(finish_reason: str | None, fn_name: str, args: dict[str, Any]) -> bool:
    """Detect cut-off tool calls (finish_reason=length or missing required arg from truncation)."""
    if finish_reason == "length":
        return True
    req = REQUIRED_TOOL_ARGS.get(fn_name)
    if req and not str(args.get(req, "")).strip():
        return True
    return False


def _select_route(
    models: dict[str, str],
    *,
    step_idx: int,
    instruction: str,
    escalate_next: bool,
    consecutive_errors: int,
    saw_image_next: bool,
    last_tool_name: str | None,
    last_tool_args: dict[str, Any] | None,
    swift_cooldown: int = 0,
    flash_streak: int = 0,
) -> tuple[str, bool, bool]:
    """Return (model_id, use_pro_effort, force_tool).

    Quota counts total tokens across all 3 models equally. Running v-swift directly
    cuts wasted trial-and-error steps in half compared to v-flash, lowering BOTH
    total tokens and Round-2 variance while keeping v-pro for complex planning/audits.
    """
    is_complex_task = any(
        k in instruction.lower()
        for k in (
            "đối chiếu", "xếp lịch", "ưu tiên", "quy chế", "thứ tự", "hoàn tiền", "hủy", "đổi đơn", "b2b", "dự thầu",
            "chấm công", "bảng lương", "thuế", "kiểm kê", "phiếu chi", "bảng mã", "tcvn", "vni",
        )
    )
    if escalate_next or consecutive_errors >= 2 or saw_image_next or (step_idx == 1 and is_complex_task):
        return models["pro"], True, False
    return models["swift"], False, False


class VNPTBuilderAgentV2(BaseAgent):
    MODEL_CONNECTION = Terminus2.MODEL_CONNECTION
    capabilities = AgentCapabilities(base_url=True)

    @staticmethod
    def name() -> str:
        return "vnpt-builder-v2"

    def version(self) -> str:
        return "2.12.0"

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

    async def _validate_outputs(self, env: BaseEnvironment) -> str:
        """Check JSON syntax & CSV UTF-8 readability of files in /app/output."""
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
            "        wb = openpyxl.load_workbook(p, read_only=True, data_only=True)\n"
            "        info = ', '.join(f'{s}:{wb[s].max_row}r' for s in wb.sheetnames[:4])\n"
            "        wb.close()\n"
            "        files[-1] += f' sheets=[{info}]'\n"
            "      except ImportError: files[-1] += ' (bỏ qua check xlsx: thiếu openpyxl)'\n"
            "      except Exception as e: issues.append(f'{p}: XLSX lỗi ({e})')\n"
            "print('FILES:', ', '.join(files) if files else '(rỗng)')\n"
            "if issues: print('ISSUES:', ' | '.join(issues))\n"
        )
        rc, out, err = await self._exec(env, f"python3 -c {shlex.quote(py)}", timeout_sec=20)
        return out.strip() if rc == 0 else f"check_err: {err or out}"

    async def _read_image_data_url(self, env: BaseEnvironment, path: str, max_dim: int = 1280) -> tuple[str | None, str]:
        if path.lower().endswith(".pdf"):
            return (
                None,
                f"{path} là tệp PDF, không phải ảnh. Hãy chạy `pdftotext -layout {shlex.quote(path)} -` trong `run_bash`; "
                f"nếu là PDF scan thì chạy `pdftoppm -png -r 150 -f 1 -l 4 {shlex.quote(path)} /tmp/pdf_p` rồi gọi `view_image` trên file PNG.",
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

    async def _run_gui_desktop(self, env: BaseEnvironment, args: dict[str, Any]) -> tuple[str, str | None]:
        action = args.get("action", "screenshot")
        take_shot = bool(args.get("take_screenshot", True))
        payload: dict[str, Any] = {"type": action}
        if action in ("click", "double_click"):
            payload["x"] = int(args.get("x", 0))
            payload["y"] = int(args.get("y", 0))
            if args.get("button"):
                payload["button"] = args["button"]
        elif action == "drag":
            payload.update({
                "x": int(args.get("x", 0)),
                "y": int(args.get("y", 0)),
                "end_x": int(args.get("end_x", 0)),
                "end_y": int(args.get("end_y", 0)),
            })
        elif action == "type":
            payload["text"] = str(args.get("text", ""))
        elif action == "key":
            payload["key"] = str(args.get("key", ""))
        elif action == "scroll":
            payload.update({
                "x": int(args.get("x", 640)),
                "y": int(args.get("y", 360)),
                "dx": int(args.get("dx", 0)),
                "dy": int(args.get("dy", 0)),
            })
        elif action == "wait":
            payload["seconds"] = float(args.get("seconds", 0.5))

        py = (
            "import json, urllib.error, urllib.request\n"
            "tok = open('/app/.gui_token').read().strip()\n"
            "hdr = {'Authorization': 'Bearer ' + tok, 'Content-Type': 'application/json'}\n"
            f"act = {action!r}\n"
            f"payload = {json.dumps(payload)!r}\n"
            "if act != 'screenshot':\n"
            "  req = urllib.request.Request('http://gui.local:8000/v1/action', data=payload.encode(), headers=hdr, method='POST')\n"
            "  try:\n"
            "    with urllib.request.urlopen(req, timeout=20) as r:\n"
            "      print('ACT:', r.read().decode('utf-8', 'replace')[:400])\n"
            "  except urllib.error.HTTPError as he:\n"
            "    print('ACT_HTTP_ERR:', he.code, he.read().decode('utf-8', 'replace')[:400])\n"
            "    raise SystemExit(1)\n"
            f"if {take_shot!r} or act == 'screenshot':\n"
            "  req2 = urllib.request.Request('http://gui.local:8000/v1/screenshot', headers={'Authorization': 'Bearer ' + tok})\n"
            "  with urllib.request.urlopen(req2, timeout=20) as r2:\n"
            "    open('/tmp/gui_shot.png', 'wb').write(r2.read())\n"
            "  print('SHOT_OK')\n"
        )
        rc, out, err = await self._exec(env, f"python3 -c {shlex.quote(py)}", timeout_sec=45)
        if rc != 0:
            return f"gui_desktop lỗi (rc={rc}): {(out + err)[:1500]}", None
        data_url = None
        if "SHOT_OK" in out:
            data_url, info = await self._read_image_data_url(env, "/tmp/gui_shot.png", max_dim=1280)
            out = f"{out.strip()}\n{info}"
        return _truncate(out.strip(), 1500), data_url

    async def _run_x11_gui(self, env: BaseEnvironment, args: dict[str, Any]) -> tuple[str, str | None]:
        raw_actions = args.get("actions")
        seq = [a for a in raw_actions if isinstance(a, dict)] if isinstance(raw_actions, list) and raw_actions else [args]
        take_shot = bool(args.get("take_screenshot", True))
        cmds = ["export DISPLAY=:99"]
        need_shot = take_shot
        for i, item in enumerate(seq):
            action = str(item.get("action") or item.get("type") or "screenshot")
            if action == "screenshot":
                need_shot = True
                continue
            if action == "click":
                cmds.append(f"xdotool mousemove {int(item.get('x', 0))} {int(item.get('y', 0))} click 1")
            elif action == "double_click":
                cmds.append(f"xdotool mousemove {int(item.get('x', 0))} {int(item.get('y', 0))} click --repeat 2 1")
            elif action == "type":
                cmds.append(f"xdotool type --delay 20 -- {shlex.quote(str(item.get('text', '')))}")
            elif action == "key":
                cmds.append(f"xdotool key -- {shlex.quote(str(item.get('key', 'Return')))}")
            elif action == "scroll":
                sdir = item.get("scroll_dir")
                dy_raw = item.get("dy")
                if not sdir and dy_raw is not None:
                    try:
                        dy_int = int(float(dy_raw))
                    except (TypeError, ValueError):
                        dy_int = -3
                    btn = "4" if dy_int > 0 else "5"
                    n = max(1, min(abs(dy_int) or 3, 20))
                else:
                    btn = "4" if sdir == "up" else "5"
                    n = max(1, min(int(item.get("scroll_clicks", 3)), 20))
                if item.get("x") is not None and item.get("y") is not None:
                    cmds.append(f"xdotool mousemove {int(item['x'])} {int(item['y'])}")
                cmds.append(f"xdotool click --repeat {n} {btn}")
            elif action == "wait":
                cmds.append(f"sleep {max(0.1, min(float(item.get('seconds', 0.5)), 10.0))}")
            if i + 1 < len(seq):
                cmds.append("sleep 0.12")
        if need_shot:
            cmds.append("sleep 0.25 && import -window root /tmp/x11_shot.png && echo SHOT_OK")
        rc, out, err = await self._exec(env, " && ".join(cmds), timeout_sec=min(45, 25 + 3 * len(seq)))
        if rc != 0:
            return f"x11_gui lỗi (rc={rc}): {(out + err)[:1500]}", None
        data_url = None
        if "SHOT_OK" in out:
            data_url, info = await self._read_image_data_url(env, "/tmp/x11_shot.png", max_dim=1280)
            out = f"{out.strip()}\n{info}"
        return _truncate(out.strip(), 1500), data_url

    async def _call_llm(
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
            "tools": TOOL_SCHEMAS,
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

        client = AsyncOpenAI(base_url=base_url, api_key=api_key, timeout=120.0, max_retries=1)
        traj = TrajectoryWriter(self.logs_dir, self.name(), self.version(), models["swift"])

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
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": user_intro},
        ]
        pinned_indices: set[int] = set()
        immutable_indices: set[int] = set()
        noise_indices: set[int] = set()
        pinned_facts: list[str] = []
        pinned_key_to_idx: dict[str, int] = {}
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
        swift_cooldown = 0
        pro_cooldown = 0
        flash_streak = 0
        finish_audit_used = False
        step_warn_sent = False
        last_tool_name: str | None = None
        last_tool_args: dict[str, Any] | None = None
        total_in = 0
        total_out = 0

        try:
            for step_idx in range(1, MAX_STEPS + 1):
                if time.monotonic() - t0 > TASK_SOFT_BUDGET_SEC:
                    traj.add_step(source="system", message="Đạt ngưỡng thời gian mềm (540s), dừng an toàn.")
                    break

                if not step_warn_sent and step_idx == STEP_WARN_AT:
                    step_warn_sent = True
                    messages.append({
                        "role": "user",
                        "content": f"Lưu ý: còn {MAX_STEPS - step_idx} bước. Hãy ưu tiên ghi kết quả vào `/app/output/`, kiểm tra ngắn gọn và gọi `finish`.",
                    })

                # Always prune stale images once a newer image arrives (saves vision tokens immediately)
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

                active_model, use_pro_effort, force_tool = _select_route(
                    models,
                    step_idx=step_idx,
                    instruction=instruction,
                    escalate_next=escalate_next or pro_cooldown > 0,
                    consecutive_errors=consecutive_errors,
                    saw_image_next=saw_image_next,
                    last_tool_name=last_tool_name,
                    last_tool_args=last_tool_args,
                    swift_cooldown=swift_cooldown,
                    flash_streak=flash_streak,
                )
                escalate_next = False
                saw_image_next = False
                if pro_cooldown > 0:
                    pro_cooldown -= 1
                if swift_cooldown > 0:
                    swift_cooldown -= 1
                if active_model == models["flash"]:
                    flash_streak += 1
                else:
                    flash_streak = 0

                resp = await self._call_llm(
                    client,
                    active_model,
                    messages,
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
                        "content": "Hãy gọi đúng một công cụ (ví dụ `run_bash`, `read_file`, `view_image`, hoặc `finish`).",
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
                        swift_cooldown = 3
                        traj_tcs.append({"tool_call_id": tc.id, "function_name": fn_name, "arguments": raw_args})
                        traj_obs.append({"content": tool_text})
                        messages.append({"role": "tool", "tool_call_id": tc.id, "content": tool_text})
                        continue

                    if _is_truncated_tool_call(finish_reason, fn_name, args):
                        tool_text = (
                            f"OUTPUT BỊ CẮT CỤT (finish_reason={finish_reason}) hoặc thiếu tham số bắt buộc ở `{fn_name}`. "
                            "KHÔNG viết comment suy luận dài trong code. Hãy viết lệnh ngắn gọn, kiểm chứng trực tiếp bằng Python."
                        )
                        consecutive_errors += 1
                        escalate_next = True
                        swift_cooldown = 3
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
                        else:
                            tsec = int(args.get("timeout_sec", 60))
                            rc, out, err = await self._exec(environment, cmd, timeout_sec=tsec)
                            combined = out + (f"\n[STDERR]\n{err}" if err else "")
                            if len(combined) > MAX_TOOL_OUT_CHARS:
                                if "/tmp/cmd_out_" in cmd:
                                    combined = _truncate(combined) + "\n(KHÔNG `cat` file overflow; dùng `read_file`/`grep`/`python3`.)"
                                else:
                                    overflow_path = f"/tmp/cmd_out_{cmd_counter}.txt"
                                    await self._upload_text(environment, overflow_path, combined[:200000])
                                    combined = _truncate(combined) + f"\n(Bản đầy đủ đã lưu tại {overflow_path} — dùng `read_file`/`grep`/`python3`, KHÔNG `cat`.)"
                            tool_text = f"exit_code={rc}\n{combined.strip() or '(empty output)'}"
                            soft_api_err = _is_soft_api_error(rc, combined)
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
                            cmd_l = cmd.lower()
                            if rc != 0 or soft_api_err or cmd_l.lstrip().startswith(NOISE_CMD_PREFIXES):
                                noise_this = True
                            elif any(kw in cmd_l for kw in ("pdftotext", "pypdf", "pdfplumber", "quy_che", "quy_uoc", "mau_nhap")):
                                pin_this = True
                            elif any(kw in cmd_l for kw in MUTATION_KEYWORDS):
                                pin_this = True
                            elif any(kw in cmd_l for kw in SCHEMA_CMD_KEYWORDS):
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
                            pin_this = False
                        elif p_l.endswith(BINARY_IMAGE_EXTS):
                            tool_text = (
                                f"{p} là tệp ảnh nhị phân, KHÔNG đọc bằng `read_file`. "
                                f"Hãy gọi `view_image` với `path={p}` để xem trực tiếp."
                            )
                            consecutive_errors += 1
                            noise_this = True
                        elif p_l.endswith(BINARY_SHEET_EXTS):
                            tool_text = (
                                f"{p} là tệp Excel nhị phân, KHÔNG đọc bằng `read_file`. "
                                "Hãy dùng `python3` + `openpyxl` trong `run_bash` để liệt kê sheet, header và dữ liệu mẫu."
                            )
                            consecutive_errors += 1
                            noise_this = True
                        else:
                            sline = max(1, int(args.get("start_line", 1)))
                            mlines = max(1, min(int(args.get("max_lines", 200)), 500))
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
                            if any(kw in p.lower() for kw in POLICY_KEYWORDS):
                                pin_this = True

                    elif fn_name == "write_file":
                        p = str(args.get("path", ""))
                        content = str(args.get("content", ""))
                        try:
                            await self._upload_text(environment, p, content)
                            tool_text = f"WROTE {p} {len(content.encode('utf-8'))}B"
                            consecutive_errors = 0
                        except Exception as we:
                            tool_text = f"Lỗi ghi tệp {p}: {we}"
                            consecutive_errors += 1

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
                        tool_text, data_url = await self._run_gui_desktop(environment, args)
                        if data_url:
                            pending_images.append(("gui_desktop_screenshot", data_url))
                            saw_image_next = True
                            consecutive_errors = 0
                            img_sig = f"{len(data_url)}:{data_url[-64:]}"
                            if call_sig == last_gui_sig and img_sig == last_gui_img_sig:
                                gui_stuck_count += 1
                                if gui_stuck_count >= 2:
                                    tool_text += (
                                        "\nCẢNH BÁO: Màn hình KHÔNG ĐỔI sau khi lặp lại cùng thao tác GUI. "
                                        "Hãy quan sát kỹ ảnh mới nhất, đổi tọa độ hoặc cách thao tác (vd double_click/key/scroll)."
                                    )
                                    escalate_next = True
                            else:
                                gui_stuck_count = 0
                            last_gui_sig, last_gui_img_sig = call_sig, img_sig
                        else:
                            consecutive_errors += 1

                    elif fn_name == "x11_gui":
                        tool_text, data_url = await self._run_x11_gui(environment, args)
                        if data_url:
                            pending_images.append(("x11_screenshot", data_url))
                            saw_image_next = True
                            consecutive_errors = 0
                            img_sig = f"{len(data_url)}:{data_url[-64:]}"
                            if call_sig == last_gui_sig and img_sig == last_gui_img_sig:
                                gui_stuck_count += 1
                                if gui_stuck_count >= 2:
                                    tool_text += (
                                        "\nCẢNH BÁO: Màn hình X11 KHÔNG ĐỔI sau khi lặp lại cùng thao tác. "
                                        "Hãy đổi tọa độ, thử double_click/key/scroll, hoặc kiểm tra cửa sổ đang focus."
                                    )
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
                            if changed or "ISSUES:" in out_check:
                                tool_text = (
                                    f"CẢNH BÁO TỰ KIỂM TRA TRƯỚC KHI FINISH:\n"
                                    f"- Tệp gốc bị đổi/xóa: {changed[:10] if changed else 'không'}\n"
                                    f"- Kiểm tra `/app/output`: {out_check}\n"
                                    "Hãy khắc phục trước khi gọi `finish` lần nữa."
                                )
                                escalate_next = True
                            elif active_model != models["pro"] and step_idx <= MAX_STEPS - 8:
                                tool_text = (
                                    f"Kiểm tra tệp ĐẠT ({out_check}). Chuyển sang `v-pro` rà soát lần cuối trước khi chốt "
                                    "để xác nhận đủ quy ước (ngày hiệu lực, hoàn tiền, lọc trạng thái, công thức) rồi mới gọi `finish`."
                                )
                                escalate_next = True
                                pro_cooldown = 2
                                swift_cooldown = 4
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

# --- Workspace layer (index, edit_file, checkpoints) ---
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

    def sync_real_files(self, paths: list[str], step_idx: int) -> None:
        """Replace bash-discovered files with ground-truth directory snapshot."""
        cleaned: list[str] = []
        for raw in paths:
            p = raw.strip()
            if not p or p.endswith("/"):
                continue
            base = p.rsplit("/", 1)[-1]
            if base in ("vnpt_kit.py",) or base.startswith("cmd_out_"):
                continue
            cleaned.append(p)
        for p in cleaned[:10]:
            self.record_file(p, f"b{step_idx}")

    def file_hint(self) -> str:
        if not self.files:
            return ""
        recent = ", ".join(list(self.files.keys())[-10:])
        return f"\nGỢI Ý TỆP ĐANG CÓ: {recent}"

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
        raw_actions = args.get("actions")
        seq = [a for a in raw_actions if isinstance(a, dict)] if isinstance(raw_actions, list) and raw_actions else [args]
        for item in seq:
            act = str(item.get("type") or item.get("action") or "")
            if act in ("click", "double_click", "drag", "scroll"):
                x, y = item.get("x", "?"), item.get("y", "?")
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
                            is_fnf = "filenotfounderror" in combined.lower() or "no such file or directory" in combined.lower()
                            if (rc == 0 and any(tok in cmd_l for tok in (">", "-o ", "--output", "tee ", "open(", "write_text", "write_bytes", "to_excel", "to_csv", "cp ", "mv ", "pdftoppm", "save("))) or is_fnf:
                                _, ls_out, _ = await self._exec(
                                    environment,
                                    "find /tmp /app/output -maxdepth 2 -type f -printf '%T@ %p\\n' 2>/dev/null | sort -rn | head -n 16 | cut -d' ' -f2-",
                                    timeout_sec=5,
                                )
                                real_paths = [ln for ln in (ls_out or "").splitlines() if ln.strip()]
                                ws_index.sync_real_files(real_paths, step_idx)
                                if is_fnf:
                                    tool_text += ws_index.file_hint()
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

# --- Unified runtime layer (smart read_file, toolkit, async jobs) ---
REQUIRED_TOOL_ARGS_V4 = {
    **REQUIRED_TOOL_ARGS_V3,
    "start_job": "command",
    "kill_job": "job_id",
}
JOB_DIR = "/tmp/vnpt_jobs"
PY_MUTATION_RE = re.compile(
    r"\b(?:requests\.(post|put|patch|delete)|post_form|post_json|method\s*=\s*['\"](POST|PUT|PATCH|DELETE)['\"])",
    re.IGNORECASE,
)
HTTP_READ_RE = re.compile(
    r"\b(?:curl|requests\.get|urllib\.request\.urlopen|http_get|\.get_json|\.get\()",
    re.IGNORECASE,
)


def _is_protected_path(path: str) -> bool:
    """Fast local check rejecting direct writes into protected source directories."""
    norm = os.path.normpath((path or "").replace("\\", "/")).replace("\\", "/")
    return any(norm == d or norm.startswith(d + "/") for d in PROTECTED_DIRS)


def _mutation_fingerprint_v4(cmd: str) -> str | None:
    """Deterministic fingerprint covering both curl and Python HTTP mutation commands."""
    fp = _mutation_fingerprint(cmd)
    if fp:
        return fp
    m = PY_MUTATION_RE.search(cmd or "")
    if not m:
        return None
    norm_cmd = re.sub(r"\s+", " ", (cmd or "").strip())
    return "py_" + hashlib.sha1(norm_cmd.encode("utf-8", "ignore")).hexdigest()[:13]


def _check_bash_guards(
    cmd: str,
    failed_pdf_paths: set[str],
    global_pdf_tripped: bool,
    completed_mutation_fps: set[str],
    uncertain_mutation_fps: set[str],
) -> tuple[str | None, str | None]:
    """Return (blocked_message, mutation_fp) for run_bash / run_parallel / start_job."""
    if OVERFLOW_CAT_RE.search(cmd):
        return "CHẶN LẶP `cat /tmp/cmd_out_*.txt`: hãy dùng `read_file` kèm `start_line`/`query`.", None
    if _should_block_pdf_retry(cmd, failed_pdf_paths, global_pdf_tripped):
        return "CHẶN CỨNG THỬ LẠI PDF BỊ TREO: hãy dùng `read_file` trên file PDF để tự chuyển OCR.", None
    mut_fp = _mutation_fingerprint_v4(cmd)
    if mut_fp and mut_fp in completed_mutation_fps:
        return "CHẶN GỬI TRÙNG THAO TÁC GHI: phương thức/URL/dữ liệu trùng thao tác đã thành công trước đó.", mut_fp
    if mut_fp and mut_fp in uncertain_mutation_fps:
        return "CHẶN GỬI LẠI SAU TIMEOUT: hãy chạy `GET` kiểm tra trạng thái trước khi gửi lại.", mut_fp
    return None, mut_fp


def _is_truncated_v4(finish_reason: str | None, fn_name: str, args: dict[str, Any]) -> bool:
    if finish_reason == "length":
        return True
    req = REQUIRED_TOOL_ARGS_V4.get(fn_name)
    if req and not str(args.get(req, "")).strip():
        return True
    if fn_name == "edit_file" and not str(args.get("target", "")):
        return True
    if fn_name == "run_parallel":
        cmds = args.get("commands")
        if not isinstance(cmds, list) or not cmds:
            return True
    return False


class VNPTBuilderAgentV4(VNPTBuilderAgentV3):
    @staticmethod
    def name() -> str:
        return "vnpt-builder-v4"

    def version(self) -> str:
        return "4.2.1"

    @staticmethod
    def _gui_desktop_payload(item: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        action = str(item.get("action") or item.get("type") or "screenshot")
        payload: dict[str, Any] = {"type": action}
        if action in ("click", "double_click"):
            payload["x"] = int(item.get("x", 0))
            payload["y"] = int(item.get("y", 0))
            if item.get("button"):
                payload["button"] = item["button"]
        elif action == "drag":
            payload.update({
                "x": int(item.get("x", 0)),
                "y": int(item.get("y", 0)),
                "end_x": int(item.get("end_x", 0)),
                "end_y": int(item.get("end_y", 0)),
            })
        elif action == "type":
            payload["text"] = str(item.get("text", ""))
        elif action == "key":
            key_alias = {
                "next": "pagedown", "page_down": "pagedown", "pgdn": "pagedown",
                "prior": "pageup", "page_up": "pageup", "pgup": "pageup",
                "escape": "esc", "return": "enter", "kp_enter": "enter",
                "backspace": "backspace", "delete": "delete", "del": "delete",
                "control": "ctrl", "control_l": "ctrl", "control_r": "ctrl",
                "alt_l": "alt", "alt_r": "alt", "shift_l": "shift", "shift_r": "shift",
                "super_l": "super", "super_r": "super", "meta": "super",
            }
            raw_keys = item.get("keys")
            if isinstance(raw_keys, list) and raw_keys:
                parts = [str(k).strip() for k in raw_keys if str(k).strip()]
            else:
                key_str = str(item.get("key") or raw_keys or "").strip()
                parts = [k.strip() for k in key_str.split("+") if k.strip()] if "+" in key_str else ([key_str] if key_str else [])
            payload["keys"] = [key_alias.get(p.lower(), p.lower() if len(p) > 1 else p) for p in parts]
        elif action == "scroll":
            dy_val = int(item.get("dy", -3))
            payload.update({
                "x": int(item.get("x", 640)),
                "y": int(item.get("y", 360)),
                "dy": dy_val if dy_val != 0 else -3,
            })
        elif action == "wait":
            payload["seconds"] = float(item.get("seconds", 0.5))
        return action, payload

    async def _run_gui_desktop(self, env: BaseEnvironment, args: dict[str, Any]) -> tuple[str, str | None]:
        """Override gui_desktop to match strict gui.local:8000 schema and support batch `actions`."""
        raw_actions = args.get("actions")
        seq = [a for a in raw_actions if isinstance(a, dict)] if isinstance(raw_actions, list) and raw_actions else [args]
        take_shot = bool(args.get("take_screenshot", True))
        payloads = [self._gui_desktop_payload(item) for item in seq]
        non_shot_payloads = [p for act, p in payloads if act != "screenshot"]
        need_shot = take_shot or any(act == "screenshot" for act, _ in payloads)

        py = (
            "import json, os, time, urllib.error, urllib.request\n"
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
            "  time.sleep(0.12)\n"
            f"if {need_shot!r}:\n"
            "  req2 = urllib.request.Request('http://gui.local:8000/v1/screenshot', headers={'Authorization': 'Bearer ' + tok})\n"
            "  with urllib.request.urlopen(req2, timeout=20) as r2:\n"
            "    open('/tmp/gui_shot.png', 'wb').write(r2.read())\n"
            "  print('SHOT_OK')\n"
        )
        rc, out, err = await self._exec(env, f"python3 -c {shlex.quote(py)}", timeout_sec=min(55, 30 + 3 * len(non_shot_payloads)))
        if rc != 0:
            return f"gui_desktop lỗi (rc={rc}): {(out + err)[:1500]}", None
        data_url = None
        if need_shot:
            data_url, shot_info = await self._read_image_data_url(env, "/tmp/gui_shot.png", max_dim=1280)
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

    async def _validate_outputs(self, env: BaseEnvironment) -> str:
        """Check JSON/CSV (including trailing blank rows)/XLSX (including uncached formulas) in /app/output."""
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
            "          issues.append(f'{p}: có {uncached} ô công thức chưa có giá trị tính sẵn (cần chạy vnpt_kit.recalc_xlsx hoặc ghi số trực tiếp)')\n"
            "      except ImportError: files[-1] += ' (bỏ qua check xlsx: thiếu openpyxl)'\n"
            "      except Exception as e: issues.append(f'{p}: XLSX lỗi ({e})')\n"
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
        use_pro_effort: bool = False,
        reasoning_effort: str = "low",
        force_tool: bool = False,
        pinned_indices: set[int] | None = None,
    ) -> Any:
        kwargs: dict[str, Any] = {
            "model": model,
            "messages": messages,
            "tools": TOOL_SCHEMAS_V4,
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

    async def _llm_summarize_text(
        self,
        client: AsyncOpenAI,
        model: str,
        path: str,
        text: str,
        instruction: str,
        query: str | None,
        cache: dict[tuple[str, int, str, str], str] | None = None,
    ) -> tuple[str, int, int]:
        """Semantic extraction via chunked LLM calls with retry/backoff and caching."""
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

        async def _call_once(prompt: str) -> tuple[str, int, int]:
            last_exc: Exception | None = None
            max_attempts = len(RATE_LIMIT_BACKOFF_SEC) + 1
            for attempt in range(max_attempts):
                try:
                    resp = await client.chat.completions.create(
                        model=model,
                        messages=[{"role": "user", "content": prompt}],
                        temperature=0,
                        stream=False,
                        max_tokens=2048,
                    )
                    content = (resp.choices[0].message.content or "").strip()
                    usage = getattr(resp, "usage", None)
                    return (
                        content,
                        int(getattr(usage, "prompt_tokens", 0) or 0),
                        int(getattr(usage, "completion_tokens", 0) or 0),
                    )
                except (RateLimitError, InternalServerError, APIConnectionError) as e:
                    last_exc = e
                    if attempt >= max_attempts - 1:
                        break
                    delay = RATE_LIMIT_BACKOFF_SEC[attempt] if isinstance(e, RateLimitError) else (1.5 * (2 ** min(attempt, 3)))
                    await asyncio.sleep(delay + random.uniform(0.2, 1.0))
                except APIStatusError as e:
                    last_exc = e
                    if e.status_code in (429, 500, 502, 503, 504) and attempt < max_attempts - 1:
                        delay = RATE_LIMIT_BACKOFF_SEC[attempt] if e.status_code == 429 else (1.5 * (2 ** min(attempt, 3)))
                        await asyncio.sleep(delay + random.uniform(0.2, 1.0))
                        continue
                    break
            raise last_exc if last_exc is not None else RuntimeError("summarize failed")

        total_pt = 0
        total_ct = 0
        parts: list[str] = []
        for idx, ch in enumerate(chunks, 1):
            label = f"phần {idx}/{len(chunks)}" if len(chunks) > 1 else "toàn văn"
            prompt = (
                f"Trích xuất đầy đủ và chính xác các quy định, con số, điều kiện ngoại lệ, định dạng đầu ra "
                f"và mốc thời gian quan trọng trong `{path}` ({label}) liên quan tới yêu cầu:\n{focus}\n\n"
                f"Trả lời ngắn gọn dạng gạch đầu dòng, giữ nguyên mã hiệu và con số gốc. "
                f"Không suy diễn thêm ngoài văn bản:\n\n{ch}"
            )
            c_txt, pt, ct = await _call_once(prompt)
            total_pt += pt
            total_ct += ct
            if c_txt:
                parts.append(c_txt)
        merged = "\n".join(parts).strip() + truncated_note
        if not merged:
            merged = "(Không trích xuất được nội dung tóm tắt — hãy dùng `query` hoặc đọc trực tiếp theo dòng.)"
        if cache is not None:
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
                summary, pt, ct = await self._llm_summarize_text(client, summary_model, p, out, instruction, query, summary_cache)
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

            more_pg = f" — còn trang {p_end + 1}–{total_pages}" if (total_pages and p_end < total_pages) else ""
            if summarize and len(raw_text) > 1200:
                summary, pt, ct = await self._llm_summarize_text(client, summary_model, p, raw_text, instruction, query, summary_cache)
                return (
                    f"[TÓM TẮT NGỮ NGHĨA `{p}` trang {p_start}–{p_end}{pg_note} ({len(raw_text)} ký tự gốc){more_pg}]\n{summary}\n"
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
                return f"PDF `{p}` (trang {p_start}–{p_end}{pg_note}{more_pg}) QUERY={query!r} HITS={len(hits)}:\n" + "\n".join(hits), [], True, 0, 0
            return _truncate(f"PDF `{p}` (trang {p_start}–{p_end}{pg_note}{more_pg}, {len(raw_text)} ký tự):\n{raw_text}"), [], True, 0, 0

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
            summary, pt, ct = await self._llm_summarize_text(client, summary_model, p, out, instruction, query, summary_cache)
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
        return True, f"JOB_STARTED id={jid} pid={pid} ({reason}). Bạn có thể tiếp tục làm việc khác; kết quả sẽ tự báo khi xong.", jid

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
                f"if [ -f {rcp} ]; then echo 'DONE|{jid}|'$(cat {rcp}); tail -n {tail_lines} {outp} 2>/dev/null | tr '\\n' ' '; echo; "
                f"elif ! kill -0 {shlex.quote(pid)} 2>/dev/null; then echo 'DONE|{jid}|-1'; tail -n {tail_lines} {outp} 2>/dev/null | tr '\\n' ' '; echo; "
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
                    tail = lines[i + 1] if (i + 1 < len(lines) and not lines[i + 1].startswith(("DONE|", "RUN|"))) else ""
                    if tail:
                        i += 1
                    j["tail"] = tail
                    finished.append(j)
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
                return f"--- [{idx}] rc={rc} ---\n{_truncate(body, 1800)}"

        results = await asyncio.gather(*(_one(i + 1, c) for i, c in enumerate(cmds)))
        return f"PARALLEL_DONE count={len(cmds)} concurrency={max_c}\n" + "\n".join(results)

    async def run(self, instruction: str, environment: BaseEnvironment, context: AgentContext) -> None:
        base_url = self.model_connection.resolved_base_url
        api_key = self.model_connection.api_key
        models = _pick_models(os.environ.get("VNPTAI_MODELS"), self.model_connection.model_id)
        route_mode = os.environ.get("VNPT_ROUTE_MODE", "pro").strip().lower()

        client = AsyncOpenAI(base_url=base_url, api_key=api_key, timeout=120.0, max_retries=1)
        traj = TrajectoryWriter(self.logs_dir, self.name(), self.version(), models["pro" if route_mode == "pro" else "swift"])

        t0 = time.monotonic()
        initial_hashes = await self._snapshot_hashes(environment)
        await self._upload_text(environment, "/tmp/vnpt_kit.py", VNPT_KIT_PY)
        _, ls_out, _ = await self._exec(
            environment,
            "ls -la /app && ls -la /app/files 2>/dev/null || true",
            timeout_sec=15,
        )

        user_intro = (
            f"### Nhiệm vụ:\n{instruction}\n\n"
            f"### Trạng thái ban đầu `/app`:\n```\n{_truncate(ls_out.strip(), 2500)}\n```\n"
            "Đã cài sẵn `/tmp/vnpt_kit.py`. Hãy dùng `read_file` cho mọi loại tệp và ghim quy chế bằng `pin_fact`."
        )
        messages: list[dict[str, Any]] = [
            {"role": "system", "content": SYSTEM_PROMPT_V4},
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
        job_counter = 0
        bg_jobs: dict[str, dict[str, Any]] = {}
        consecutive_errors = 0
        recent_sigs: list[str] = []
        recent_err_outs: list[str] = []
        ok_cmd_steps: dict[str, int] = {}
        last_gui_sig: str | None = None
        last_gui_img_sig: str | None = None
        gui_stuck_count = 0
        escalate_next = False
        saw_image_next = False
        pro_cooldown = 0
        finish_audit_used = False
        pro_finish_bounces = 0
        step_warn_sent = False
        finalize_mode_sent = False
        failed_pdf_paths: set[str] = set()
        global_pdf_tripped = False
        completed_mutation_fps: set[str] = set()
        uncertain_mutation_fps: set[str] = set()
        summary_cache: dict[tuple[str, int, str, str], str] = {}
        read_file_counts: dict[str, int] = {}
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
                            "Dừng đọc phân trang hoặc khám phá mới. Chạy script ghi kết quả đã xác minh (không tự bịa tệp rỗng `[]`/`{}`), kiểm tra nhẹ (<=10s) rồi gọi `finish` ngay."
                        ),
                    })

                finished_events = await self._poll_bg_jobs(environment, bg_jobs)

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
                step_effort = "medium" if (
                    step_idx == 1
                    or escalate_next
                    or pro_cooldown > 0
                    or consecutive_errors >= 1
                    or finish_audit_used
                ) else "low"
                escalate_next = False
                saw_image_next = False
                if pro_cooldown > 0:
                    pro_cooldown -= 1

                # Attach transient WorkspaceIndex + newly completed background jobs
                transient_parts: list[str] = []
                job_note = format_job_notifications(finished_events)
                if job_note:
                    transient_parts.append(job_note)
                running_labels = [f"{j['id']}({j['label'] or 'job'})" for j in bg_jobs.values() if j["status"] == "running"]
                if running_labels:
                    transient_parts.append("- Tác vụ nền đang chạy: " + ", ".join(running_labels))
                idx_block = ws_index.render()
                if idx_block:
                    transient_parts.append(idx_block)
                view_messages = _build_windowed_messages(
                    messages,
                    immutable_indices=immutable_indices,
                    pinned_indices=pinned_indices,
                )
                send_messages = _attach_index_block(view_messages, "\n\n".join(transient_parts))

                rem_llm = max(15.0, TASK_SOFT_BUDGET_SEC - (time.monotonic() - t0))
                llm_cap = min(55.0, rem_llm)
                try:
                    resp = await asyncio.wait_for(
                        self._call_llm_v4(
                            client,
                            active_model,
                            send_messages,
                            use_pro_effort=use_pro_effort,
                            reasoning_effort=step_effort,
                            force_tool=force_tool,
                            pinned_indices=pinned_indices,
                        ),
                        timeout=llm_cap,
                    )
                except asyncio.TimeoutError:
                    resp = None
                    rem_after = TASK_SOFT_BUDGET_SEC - (time.monotonic() - t0)
                    for round_idx in range(2):
                        if round_idx > 0:
                            if rem_after < 75.0:
                                break
                            await asyncio.sleep(3.0)
                            rem_after = TASK_SOFT_BUDGET_SEC - (time.monotonic() - t0)
                        for fb_key in ("swift", "flash"):
                            fb_model = models.get(fb_key)
                            if not fb_model or rem_after < 45.0:
                                continue
                            if round_idx == 0 and fb_model == active_model:
                                continue
                            active_model = fb_model
                            try:
                                resp = await asyncio.wait_for(
                                    self._call_llm_v4(
                                        client,
                                        active_model,
                                        send_messages,
                                        use_pro_effort=False,
                                        reasoning_effort="low",
                                        force_tool=force_tool,
                                        pinned_indices=pinned_indices,
                                    ),
                                    timeout=min(45.0, rem_after - 10.0),
                                )
                                break
                            except asyncio.TimeoutError:
                                rem_after = TASK_SOFT_BUDGET_SEC - (time.monotonic() - t0)
                                continue
                        if resp is not None:
                            break
                    if resp is None:
                        traj.add_step(
                            source="system",
                            message=f"LLM timeout ({int(llm_cap)}s + swift/flash fallback x2) ở bước {step_idx} — dừng an toàn.",
                        )
                        break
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
                        "content": "Hãy gọi công cụ (ví dụ `read_file`, `run_bash`, `edit_file`, `start_job`, `run_parallel`, hoặc `finish`). Có thể gọi nhiều `read_file` độc lập trong cùng một lượt.",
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

                    call_sig = f"{fn_name}:{json.dumps(args, sort_keys=True, ensure_ascii=False)}"
                    recent_sigs.append(call_sig)
                    if len(recent_sigs) > 10:
                        recent_sigs.pop(0)
                    if fn_name not in ("gui_desktop", "x11_gui", "finish", "check_jobs") and recent_sigs.count(call_sig) >= 3:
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
                        trunc_note = (
                            f"\nLƯU Ý: đã cắt ({len(raw_fact)} -> {PIN_FACT_MAX_CHARS}). Hãy tách sang `key` khác nếu cần."
                            if len(raw_fact) > PIN_FACT_MAX_CHARS else ""
                        )
                        tool_text = f"Đã ghim quy tắc #{len(pinned_facts)}" + (f" (key='{pkey}')" if pkey else "") + f": {fact}{trunc_note}"
                        consecutive_errors = 0

                    elif fn_name == "read_file":
                        rp = str(args.get("path", "")).strip()
                        tool_text, imgs, ok, sp, sc = await self._unified_read_file(
                            environment, client, models["swift"], instruction, args, failed_pdf_paths, summary_cache,
                        )
                        total_in += sp
                        total_out += sc
                        for lbl, du in imgs:
                            pending_images.append((lbl, du))
                            saw_image_next = True
                        consecutive_errors = 0 if ok else consecutive_errors + 1
                        if ok and rp and not rp.lower().endswith(BINARY_IMAGE_EXTS) and not bool(args.get("summarize")):
                            read_file_counts[rp] = read_file_counts.get(rp, 0) + 1
                            if read_file_counts[rp] >= 4:
                                tool_text += (
                                    f"\n\n⚠️ ĐÃ ĐỌC `{rp}` {read_file_counts[rp]} LẦN. "
                                    "Dừng đọc phân trang thủ công — hãy viết 1 script Python ngắn (lọc/regex/tổng hợp bằng `vnpt_kit`) "
                                    "để xử lý toàn bộ tệp trong 1 lượt."
                                )
                        if ok and (bool(args.get("summarize")) or any(kw in rp.lower() for kw in POLICY_KEYWORDS)):
                            pin_this = True

                    elif fn_name == "start_job":
                        job_cmd = str(args.get("command", ""))
                        blocked_j, _ = _check_bash_guards(job_cmd, failed_pdf_paths, global_pdf_tripped, completed_mutation_fps, uncertain_mutation_fps)
                        if blocked_j:
                            tool_text = blocked_j
                            consecutive_errors += 1
                            noise_this = True
                        else:
                            job_counter += 1
                            ok, tool_text, _ = await self._start_bg_job(
                                environment,
                                bg_jobs,
                                job_counter,
                                job_cmd,
                                str(args.get("label", "") or ""),
                                _safe_int(args.get("mem_mb_est"), 256),
                            )
                            consecutive_errors = 0 if ok else consecutive_errors + 1

                    elif fn_name == "check_jobs":
                        jid_filter = str(args.get("job_id") or "").strip() or None
                        tlines = max(10, min(_safe_int(args.get("tail_lines"), 80), 200))
                        await self._poll_bg_jobs(environment, bg_jobs, tail_lines=tlines)
                        items = [bg_jobs[jid_filter]] if (jid_filter and jid_filter in bg_jobs) else list(bg_jobs.values())
                        if not items:
                            tool_text = "Không có tác vụ nền nào."
                        else:
                            lines = []
                            for j in items:
                                lines.append(f"- {j['id']} ({j['label'] or 'job'}) status={j['status']} rc={j.get('rc')} tail={(j.get('tail') or '')[:300]}")
                            tool_text = "\n".join(lines)
                        consecutive_errors = 0

                    elif fn_name == "kill_job":
                        jid = str(args.get("job_id", "")).strip()
                        j = bg_jobs.get(jid)
                        if not j:
                            tool_text = f"Không tìm thấy tác vụ nền `{jid}`."
                            consecutive_errors += 1
                        else:
                            await self._exec(environment, f"kill -TERM -{j['pid']} 2>/dev/null || kill -TERM {j['pid']} 2>/dev/null || true", timeout_sec=8)
                            j["status"] = "killed"
                            tool_text = f"Đã dừng tác vụ nền `{jid}` (pid={j['pid']})."
                            consecutive_errors = 0

                    elif fn_name == "run_parallel":
                        remaining = TASK_SOFT_BUDGET_SEC - (time.monotonic() - t0)
                        cap = 10 if finalize_mode else 45
                        tsec = _cap_timeout(args.get("timeout_sec"), remaining, default=min(40, cap), hard_cap=cap)
                        tool_text = await self._run_parallel(
                            environment,
                            list(args.get("commands") or []),
                            tsec,
                            step_idx=step_idx,
                            ws_index=ws_index,
                            failed_pdf_paths=failed_pdf_paths,
                            global_pdf_tripped=global_pdf_tripped,
                            completed_mutation_fps=completed_mutation_fps,
                            uncertain_mutation_fps=uncertain_mutation_fps,
                        )
                        consecutive_errors = 0

                    elif fn_name == "run_bash":
                        cmd_counter += 1
                        cmd = str(args.get("command", ""))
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
                                if "/tmp/cmd_out_" in cmd:
                                    combined = _truncate(combined)
                                else:
                                    overflow_path = f"/tmp/cmd_out_{cmd_counter}.txt"
                                    await self._upload_text(environment, overflow_path, combined[:200000])
                                    ws_index.record_overflow(overflow_path, len(combined))
                                    combined = _truncate(combined) + f"\n(Bản đầy đủ tại {overflow_path} — dùng `read_file`/`query`, KHÔNG `cat`.)"
                            tool_text = f"exit_code={rc}\n{combined.strip() or '(empty output)'}"
                            soft_api_err = _is_soft_html_or_api_error(rc, combined)
                            cmd_l = cmd.lower()
                            is_fnf = "filenotfounderror" in combined.lower() or "no such file or directory" in combined.lower()
                            if (rc == 0 and any(tok in cmd_l for tok in (">", "-o ", "--output", "tee ", "open(", "write_text", "write_bytes", "to_excel", "to_csv", "cp ", "mv ", "pdftoppm", "save("))) or is_fnf:
                                _, ls_out, _ = await self._exec(
                                    environment,
                                    "find /tmp /app/output -maxdepth 2 -type f -printf '%T@ %p\\n' 2>/dev/null | sort -rn | head -n 16 | cut -d' ' -f2-",
                                    timeout_sec=5,
                                )
                                real_paths = [ln for ln in (ls_out or "").splitlines() if ln.strip()]
                                ws_index.sync_real_files(real_paths, step_idx)
                                if is_fnf:
                                    tool_text += ws_index.file_hint()
                            tool_text += _timeout_hint(cmd_l, rc)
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
                            if rc != 0 or soft_api_err or cmd_l.lstrip().startswith(NOISE_CMD_PREFIXES):
                                noise_this = True
                            elif any(kw in cmd_l for kw in MUTATION_KEYWORDS) or any(kw in cmd_l for kw in SCHEMA_CMD_KEYWORDS):
                                pin_this = True

                    elif fn_name == "write_file":
                        p = str(args.get("path", ""))
                        content = str(args.get("content", ""))
                        if await self._is_protected_in_container(environment, p):
                            tool_text = f"CHẶN GHI TỆP GỐC (g.gate): `{p}` nằm trong thư mục dữ liệu gốc được bảo vệ."
                            consecutive_errors += 1
                            noise_this = True
                        else:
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
                        if await self._is_protected_in_container(environment, p):
                            tool_text = f"CHẶN SỬA TỆP GỐC (g.gate): `{p}` nằm trong thư mục dữ liệu gốc được bảo vệ."
                            consecutive_errors += 1
                            noise_this = True
                        else:
                            ok, info = await self._edit_file(environment, p, str(args.get("target", "")), str(args.get("replacement", "")))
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
                        data_url, info = await self._read_image_data_url(environment, p, max_dim=_safe_int(args.get("max_dim"), 1280))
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
                            tool_text, data_url = await asyncio.wait_for(self._run_gui_desktop(environment, args), timeout=cap_gui)
                        except asyncio.TimeoutError:
                            tool_text, data_url = f"gui_desktop lỗi (rc=124): Quá thời gian chờ ({int(cap_gui)}s)", None
                        if data_url:
                            img_sig = f"{len(data_url)}:{data_url[-64:]}"
                            if img_sig == last_gui_img_sig and (bool(args.get("actions")) or str(args.get("action") or "screenshot") != "screenshot"):
                                await asyncio.sleep(0.6)
                                try:
                                    _, settle_url = await asyncio.wait_for(
                                        self._run_gui_desktop(environment, {"action": "screenshot", "take_screenshot": True}),
                                        timeout=10.0,
                                    )
                                    if settle_url:
                                        data_url = settle_url
                                        img_sig = f"{len(data_url)}:{data_url[-64:]}"
                                except asyncio.TimeoutError:
                                    pass
                            pending_images.append(("gui_desktop_screenshot", data_url))
                            saw_image_next = True
                            consecutive_errors = 0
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
                            tool_text, data_url = await asyncio.wait_for(self._run_x11_gui(environment, args), timeout=cap_x11)
                        except asyncio.TimeoutError:
                            tool_text, data_url = f"x11_gui lỗi (rc=124): Quá thời gian chờ ({int(cap_x11)}s)", None
                        if data_url:
                            img_sig = f"{len(data_url)}:{data_url[-64:]}"
                            if img_sig == last_gui_img_sig and (bool(args.get("actions")) or str(args.get("action") or "screenshot") != "screenshot"):
                                await asyncio.sleep(0.6)
                                try:
                                    _, settle_url = await asyncio.wait_for(
                                        self._run_x11_gui(environment, {"action": "screenshot"}),
                                        timeout=10.0,
                                    )
                                    if settle_url:
                                        data_url = settle_url
                                        img_sig = f"{len(data_url)}:{data_url[-64:]}"
                                except asyncio.TimeoutError:
                                    pass
                            pending_images.append(("x11_screenshot", data_url))
                            saw_image_next = True
                            consecutive_errors = 0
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
                        tool_text = f"Đã chuyển bước tiếp theo sang `{models['pro']}`. Lý do: {args.get('reason', '')}"

                    elif fn_name == "finish":
                        summary = str(args.get("summary", ""))
                        remaining = TASK_SOFT_BUDGET_SEC - (time.monotonic() - t0)
                        if not finish_audit_used:
                            finish_audit_used = True
                            still_running = [f"{j['id']}({j['label'] or 'job'})" for j in bg_jobs.values() if j["status"] == "running"]
                            now_hashes = await self._snapshot_hashes(environment)
                            changed = [k for k, v in initial_hashes.items() if now_hashes.get(k) != v]
                            out_check = await self._validate_outputs(environment)
                            if (still_running and not finalize_mode) or changed or "ISSUES:" in out_check:
                                tool_text = (
                                    f"CẢNH BÁO TỰ KIỂM TRA TRƯỚC KHI FINISH:\n"
                                    f"- Tác vụ nền còn chạy: {', '.join(still_running) if still_running else 'không'}\n"
                                    f"- Tệp gốc bị đổi/xóa: {changed[:10] if changed else 'không'}\n"
                                    f"- Kiểm tra `/app/output`: {out_check}\n"
                                    "Hãy chờ/dừng tác vụ nền hoặc khắc phục lỗi trước khi gọi `finish` lần nữa."
                                )
                                escalate_next = True
                                pro_cooldown = 4
                            elif active_model != models["pro"] and step_idx <= MAX_STEPS - 4 and remaining >= 45:
                                pro_finish_bounces += 1
                                tool_text = f"Kiểm tra tệp ĐẠT ({out_check}). Chuyển sang `v-pro` rà soát lần cuối trước khi chốt."
                                escalate_next = True
                                pro_cooldown = 4
                            else:
                                tool_text = f"Tự kiểm tra ĐẠT (dữ liệu gốc nguyên vẹn). {out_check}. Kết thúc: {summary}"
                                should_finish = True
                        elif (
                            active_model != models["pro"]
                            and pro_finish_bounces < 2
                            and step_idx <= MAX_STEPS - 4
                            and remaining >= 45
                        ):
                            pro_finish_bounces += 1
                            out_check = await self._validate_outputs(environment)
                            tool_text = (
                                f"Chưa thể chốt từ `{active_model}`. Chuyển sang `v-pro` kiểm tra phân trang/quy chế và `/app/output` ({out_check}) trước khi chấp nhận `finish`."
                            )
                            escalate_next = True
                            pro_cooldown = 4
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
            try:
                await self._cleanup_bg_jobs(environment, bg_jobs)
            except Exception:
                pass
            await client.close()
            context.n_input_tokens = total_in
            context.n_output_tokens = total_out
            traj.flush()

class VNPTBuilderAgent(VNPTBuilderAgentV4):
    """Primary unversioned Track 2 harness entry point (`vnpt_agent.agent:VNPTBuilderAgent`)."""

    @staticmethod
    def name() -> str:
        return "vnpt-builder"
