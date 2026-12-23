"""VNPT AI Hackathon 2026 Track 2 comprehensive harness v2 (BaseAgent + AsyncOpenAI).

Consolidates all verified root-cause fixes into one coherent architecture:
- Windows/Linux safe file transfers via upload_file (zero WinError 206)
- Strict image magic-byte validation + PDF rejection + gateway 500 corrupt-image recovery
- Anti-overflow loop protection (8KB cap, read_file hint, never re-save /tmp/cmd_out_ reads)
- Duplicate call & write-idempotency guardrails
- Pinned policy/facts memory immune to sliding-window compaction
- Upgraded 3-model routing (v-swift default for reasoning/vision, v-pro for complex planning
  & final audit, v-flash only for routine follow-up mechanical commands)
- Automated pre-finish g.gate verification (SHA-256 untouched source dirs + JSON/CSV validity)
"""
from __future__ import annotations

import asyncio
import json
import os
import pathlib
import random
import re
import shlex
import tempfile
import time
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

from .tools_v2 import SYSTEM_PROMPT, TOOL_SCHEMAS
from .trajectory import TrajectoryWriter

MAX_TOOL_OUT_CHARS = 8000
MAX_STEPS = 64
TASK_SOFT_BUDGET_SEC = 540
MAX_HISTORY_CHARS = 32000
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

    keep_recent = 4 if aggressive else 6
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
                cap, tier = (650 if aggressive else 1400), "pinned"
            else:
                cap, tier = (260 if aggressive else 480), "normal"
            if len(content) > cap:
                msg["content"] = _compact_tool_output(content, cap, tier)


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
        action = args.get("action", "screenshot")
        take_shot = bool(args.get("take_screenshot", True))
        cmds = ["export DISPLAY=:99"]
        if action == "click":
            cmds.append(f"xdotool mousemove {int(args.get('x', 0))} {int(args.get('y', 0))} click 1")
        elif action == "double_click":
            cmds.append(f"xdotool mousemove {int(args.get('x', 0))} {int(args.get('y', 0))} click --repeat 2 1")
        elif action == "type":
            cmds.append(f"xdotool type --delay 20 -- {shlex.quote(str(args.get('text', '')))}")
        elif action == "key":
            cmds.append(f"xdotool key -- {shlex.quote(str(args.get('key', 'Return')))}")
        elif action == "scroll":
            btn = "4" if args.get("scroll_dir") == "up" else "5"
            n = max(1, min(int(args.get("scroll_clicks", 3)), 20))
            if args.get("x") is not None and args.get("y") is not None:
                cmds.append(f"xdotool mousemove {int(args['x'])} {int(args['y'])}")
            cmds.append(f"xdotool click --repeat {n} {btn}")
        elif action == "wait":
            cmds.append(f"sleep {max(0.1, min(float(args.get('seconds', 0.5)), 10.0))}")
        if take_shot or action == "screenshot":
            cmds.append("sleep 0.25 && import -window root /tmp/x11_shot.png && echo SHOT_OK")
        rc, out, err = await self._exec(env, " && ".join(cmds), timeout_sec=30)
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
