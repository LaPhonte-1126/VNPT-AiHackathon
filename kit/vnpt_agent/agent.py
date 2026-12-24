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

import ast
import asyncio
import difflib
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



# --- Core layer (compaction, routing, guards) ---
MAX_TOOL_OUT_CHARS = 8000
MAX_STEPS = 75
TASK_SOFT_BUDGET_SEC = 540
MAX_HISTORY_CHARS = 20000
STEP_WARN_AT = 55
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
                        if fn.get("name") == "pin_fact":
                            fn["arguments"] = '{"fact": "(đã ghim)"}'
                        else:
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
    ledger: list[str] | None = None,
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
        # Keep the mid-history marker static so earlier prefix tokens stay cache-friendly;
        # the dynamic action ledger is appended at the tail inside transient_parts.
        marker = {
            "role": "user",
            "content": (
                "[Đã rút gọn bớt lịch sử cũ để giữ ngữ cảnh gọn; quy tắc đã ghim và chỉ mục tệp vẫn giữ nguyên. "
                "Nếu cần tra lại chi tiết bước cũ, dùng read_file('/tmp/vnpt_ws/transcript.jsonl', query='...').]"
            ),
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
FINALIZE_STEP_AT = 64

ENV_PROBE_CMD = (
    "ls -la /app && ls -la /app/files 2>/dev/null || true; "
    "echo '___VNPT_ENV___'; "
    "python3 - <<'EOF'\n"
    "import importlib.util, os, shutil\n"
    "cmds = [c for c in ('tesseract','pdftotext','pdftoppm','libreoffice','convert','xdotool','jq') if shutil.which(c)]\n"
    "no_cmds = [c for c in ('tesseract','pdftotext','pdftoppm','libreoffice','convert','xdotool','jq') if not shutil.which(c)]\n"
    "pkgs = [p for p in ('openpyxl','PIL','pypdf','pandas','requests','fitz') if importlib.util.find_spec(p)]\n"
    "no_pkgs = [p for p in ('openpyxl','PIL','pypdf','pandas','requests','fitz') if not importlib.util.find_spec(p)]\n"
    "surf = []\n"
    "if os.path.exists('/app/.session'): surf.append('session=/app/.session')\n"
    "if os.path.exists('/app/.gui_token'): surf.append('gui_api=/app/.gui_token')\n"
    "if os.environ.get('DISPLAY'): surf.append('x11=' + os.environ['DISPLAY'])\n"
    "print('CLI_OK=' + ','.join(cmds or ['none']))\n"
    "print('CLI_NO=' + ','.join(no_cmds or ['none']))\n"
    "print('PKG_OK=' + ','.join(pkgs or ['none']))\n"
    "print('PKG_NO=' + ','.join(no_pkgs or ['none']))\n"
    "print('SURF=' + ','.join(surf or ['cli_only']))\n"
    "hosts = []\n"
    "try:\n"
    "  for ln in open('/etc/hosts', encoding='utf-8', errors='replace'):\n"
    "    s = ln.split('#', 1)[0].split()\n"
    "    if len(s) >= 2:\n"
    "      for h in s[1:]:\n"
    "        if h not in ('localhost','ip6-localhost','ip6-loopback','ip6-allnodes','ip6-allrouters') and ('.' in h or h.endswith('local')):\n"
    "          if h not in hosts: hosts.append(h)\n"
    "except OSError: pass\n"
    "print('HOSTS=' + ','.join(hosts[:12] or ['none']))\n"
    "afiles = []\n"
    "for dp, dns, fns in os.walk('/app'):\n"
    "  dns[:] = [d for d in sorted(dns) if not d.startswith('.') and d != 'output' and d != '__pycache__']\n"
    "  rel_depth = dp.count(os.sep) - '/app'.count(os.sep)\n"
    "  if rel_depth >= 3: dns[:] = []\n"
    "  for fn in sorted(fns):\n"
    "    if fn.startswith('.'): continue\n"
    "    afiles.append(os.path.join(dp, fn))\n"
    "    if len(afiles) >= 30: break\n"
    "  if len(afiles) >= 30: break\n"
    "print('APP_FILES=' + '|'.join(afiles))\n"
    "import json, subprocess, time, zipfile, xml.etree.ElementTree as ET\n"
    "schemas, t_start = [], time.monotonic()\n"
    "for fp in afiles:\n"
    "  if len(schemas) >= 8 or (time.monotonic() - t_start) > 4.0: break\n"
    "  fl = fp.lower()\n"
    "  try:\n"
    "    if fl.endswith('.xlsx') and zipfile.is_zipfile(fp):\n"
    "      with zipfile.ZipFile(fp) as zf:\n"
    "        if 'xl/workbook.xml' in zf.namelist():\n"
    "          root = ET.fromstring(zf.read('xl/workbook.xml'))\n"
    "          names = [el.attrib.get('name','') for el in root.iter() if el.tag.endswith('}sheet') and el.attrib.get('name')]\n"
    "          if names: schemas.append(f'{fp}: sheets=' + ','.join(names[:8]))\n"
    "    elif fl.endswith(('.csv', '.tsv')):\n"
    "      with open(fp, 'r', encoding='utf-8-sig', errors='replace') as f:\n"
    "        hdr = f.readline().strip()[:140]\n"
    "        cnt = 1\n"
    "        for _ in f:\n"
    "          cnt += 1\n"
    "          if cnt > 20000: break\n"
    "      cstr = f'{cnt}+' if cnt > 20000 else str(cnt)\n"
    "      schemas.append(f'{fp}: ~{cstr} lines, hdr={hdr}')\n"
    "    elif fl.endswith('.json') and os.path.getsize(fp) <= 262144:\n"
    "      data = json.load(open(fp, encoding='utf-8-sig', errors='replace'))\n"
    "      if isinstance(data, list): schemas.append(f'{fp}: json list[{len(data)}]')\n"
    "      elif isinstance(data, dict): schemas.append(f'{fp}: json dict keys=' + ','.join(list(data.keys())[:8]))\n"
    "    elif fl.endswith('.pdf') and shutil.which('pdfinfo'):\n"
    "      r = subprocess.run(['pdfinfo', fp], capture_output=True, text=True, timeout=3)\n"
    "      for ln in (r.stdout or '').splitlines():\n"
    "        if ln.startswith('Pages:'):\n"
    "          schemas.append(f'{fp}: pdf {ln.split(\":\",1)[1].strip()}p'); break\n"
    "  except Exception: pass\n"
    "if schemas: print('FILE_SCHEMA=' + ' || '.join(s[:140] for s in schemas))\n"
    "EOF"
)


def _extract_probe_files(raw: str) -> list[str]:
    """Extract ground-truth file paths discovered by ENV_PROBE_CMD."""
    if "___VNPT_ENV___" not in raw:
        return []
    _, probe_part = raw.split("___VNPT_ENV___", 1)
    for line in probe_part.splitlines():
        if line.startswith("APP_FILES="):
            val = line.split("=", 1)[1].strip()
            return [p.strip() for p in val.split("|") if p.strip()]
    return []


def _extract_probe_surfaces(raw: str) -> tuple[bool, bool, bool]:
    """Return (probed, has_gui_api, has_x11) from ENV_PROBE_CMD output."""
    if "___VNPT_ENV___" not in raw:
        return False, True, True
    _, probe_part = raw.split("___VNPT_ENV___", 1)
    for line in probe_part.splitlines():
        if line.startswith("SURF="):
            val = line.split("=", 1)[1].strip()
            return True, ("gui_api=" in val), ("x11=" in val)
    return False, True, True


def _extract_probe_hosts(raw: str) -> list[str]:
    """Extract non-localhost hostnames from ENV_PROBE_CMD output."""
    if "___VNPT_ENV___" not in raw:
        return []
    _, probe_part = raw.split("___VNPT_ENV___", 1)
    for line in probe_part.splitlines():
        if line.startswith("HOSTS="):
            val = line.split("=", 1)[1].strip()
            if val and val != "none":
                return [h.strip() for h in val.split(",") if h.strip()]
    return []


def _extract_probe_schema(raw: str) -> str:
    """Extract lightweight file-structure summary lines from ENV_PROBE_CMD output."""
    if "___VNPT_ENV___" not in raw:
        return ""
    _, probe_part = raw.split("___VNPT_ENV___", 1)
    for line in probe_part.splitlines():
        if line.startswith("FILE_SCHEMA="):
            val = line.split("=", 1)[1].strip()
            if val:
                return "\n".join(f"- {s.strip()}" for s in val.split("||") if s.strip())
    return ""


_OUTPUT_PATH_RE = re.compile(r"/app/output/[^\s'\"`,;)\]>]+")


def _extract_expected_outputs(instruction: str) -> list[str]:
    """Extract explicitly requested `/app/output/...` filenames from the task instruction."""
    seen: list[str] = []
    for m in _OUTPUT_PATH_RE.finditer(instruction or ""):
        p = m.group(0).rstrip(".:;")
        if p and not p.endswith("/") and p not in seen:
            seen.append(p)
    return seen[:12]


def _format_env_probe(raw: str) -> tuple[str, str, str]:
    """Split ls output and probe block -> (ls_part, intro_block, compact_hint)."""
    if "___VNPT_ENV___" not in raw:
        return raw.strip(), "", ""
    ls_part, probe_part = raw.split("___VNPT_ENV___", 1)
    kv: dict[str, str] = {}
    for line in probe_part.splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            kv[k.strip()] = v.strip()
    cli_ok = kv.get("CLI_OK", "?")
    cli_no = kv.get("CLI_NO", "none")
    pkg_ok = kv.get("PKG_OK", "?")
    pkg_no = kv.get("PKG_NO", "none")
    surf = kv.get("SURF", "?")
    hosts = kv.get("HOSTS", "none")
    intro = (
        f"Môi trường có sẵn: công cụ=[{cli_ok}] | gói Python=[{pkg_ok}] | bề mặt=[{surf}]"
        + (f" | hosts=[{hosts}]" if hosts and hosts != "none" else "")
        + ".\n"
        f"KHÔNG có (đừng gọi thử): công cụ=[{cli_no}] | gói Python=[{pkg_no}]."
    )
    hint = f"bề mặt=[{surf}], thiếu=[{cli_no}; {pkg_no}]"
    return ls_part.strip(), intro, hint


def _check_py_syntax(path: str, content: str) -> str | None:
    """Validate Python source on the host via ast.parse; return concise warning or None."""
    if not path.lower().endswith(".py"):
        return None
    try:
        ast.parse(content, filename=path)
        return None
    except SyntaxError as exc:
        line_txt = (exc.text or "").strip()[:120]
        return (
            f"CẢNH BÁO CÚ PHÁP PYTHON dòng {exc.lineno}, cột {exc.offset}: {exc.msg}"
            + (f" (`{line_txt}`)" if line_txt else "")
            + ". Hãy sửa ngay bằng `edit_file`/`write_file` trước khi chạy."
        )


def _safe_int(value: Any, default: int) -> int:
    try:
        return int(value) if value is not None else default
    except (TypeError, ValueError):
        return default


def _cap_timeout(requested: Any, remaining_sec: float, *, default: int = 45, hard_cap: int = 60) -> int:
    req = max(5, min(_safe_int(requested, default), hard_cap))
    return max(5, min(req, int(max(5.0, remaining_sec))))


_MOD_HINT_MAP: dict[str, str] = {
    "openpyxl": "dùng `vnpt_kit.read_xlsx_sheets` / `update_xlsx_cells` / `write_xlsx` (thuần stdlib)",
    "pypdf": "dùng `vnpt_kit.read_pdf` (hoặc `pdftoppm` + `view_image` nếu là PDF scan)",
    "pypdf2": "dùng `vnpt_kit.read_pdf` (hoặc `pdftoppm` + `view_image` nếu là PDF scan)",
    "fitz": "dùng `vnpt_kit.read_pdf` (hoặc `pdftoppm` + `view_image` nếu là PDF scan)",
    "pdfminer": "dùng `vnpt_kit.read_pdf` (hoặc `pdftoppm` + `view_image` nếu là PDF scan)",
    "pil": "dùng `view_image` trực tiếp trên tệp ảnh (hoặc `convert` CLI nếu cần đổi cỡ)",
    "pytesseract": "container không có OCR python; dùng `pdftoppm` + `view_image` (hoặc `read_file` trực tiếp)",
    "requests": "dùng `vnpt_kit.HttpSession` (hoặc `urllib.request` / `curl`)",
    "pandas": "dùng `vnpt_kit.read_table` + `csv`/`json` stdlib",
}
_MOD_NOT_FOUND_RE = re.compile(r"ModuleNotFoundError:\s*No module named ['\"]([^'\"]+)['\"]")


def _error_hint(combined: str) -> str:
    """Return a concise 1-line recovery hint for known missing-package/tool failures."""
    m = _MOD_NOT_FOUND_RE.search(combined or "")
    if m:
        mod = m.group(1).split(".")[0].strip()
        tip = _MOD_HINT_MAP.get(mod.lower())
        if tip:
            return f"\nGỢI Ý THAY `{mod}`: không có gói này trong container — hãy {tip}."
    cl = (combined or "").lower()
    if "tesseract" in cl and ("not found" in cl or "no such file" in cl):
        return "\nGỢI Ý OCR: container không có `tesseract` — dùng `pdftoppm` + `view_image` (hoặc `read_file` trực tiếp)."
    if "syntaxerror" in cl and 'file "<string>"' in cl:
        return "\nGỢI Ý: Tránh nhét Python nhiều dòng vào `python3 -c` (dễ vỡ dấu ngoặc). Hãy lưu bằng `write_file(path='/tmp/run.py', content=..., verify_cmd='python3 /tmp/run.py')`."
    if ("module 'vnpt_kit' has no attribute" in cl) or ("cannot import name" in cl and "from 'vnpt_kit'" in cl):
        return "\nGỢI Ý `vnpt_kit`: hàm có sẵn gồm `read_file`, `read_table`, `read_xlsx_sheets`, `read_pdf`, `read_docx`, `read_xml`, `read_json`, `write_json`, `write_csv`, `write_xlsx`, `search_files`, `http_forms`, `extract_tables`, `HttpSession`, `http_get`, `get_json`, `post_json`, `post_form`."
    return ""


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
    env_hint: str = ""
    ledger: list[str] = field(default_factory=list)
    app_files: list[str] = field(default_factory=list)

    def record_action(self, step_idx: int, summary: str) -> None:
        s = re.sub(r"\s+", " ", (summary or "").strip())[:95]
        if not s:
            return
        self.ledger.append(f"b{step_idx}: {s}")
        if len(self.ledger) > 24:
            self.ledger.pop(0)

    def suggest_similar_paths(self, err_text: str) -> str:
        """Suggest up to 2 close real paths when a command hits FileNotFoundError."""
        pool = list(dict.fromkeys([*self.app_files, *self.files.keys()]))
        if not pool:
            return ""
        cand_re = re.compile(r"['\"]?(/[^\s'\"]+\.[A-Za-z0-9]{1,8}|[A-Za-z0-9_.\-]+\.[A-Za-z0-9]{1,8})['\"]?")
        bad = [m.group(1) for m in cand_re.finditer(err_text or "")]
        if not bad:
            return ""
        by_base: dict[str, list[str]] = {}
        for p in pool:
            by_base.setdefault(p.rsplit("/", 1)[-1], []).append(p)
        hits: list[str] = []
        for token in bad[:3]:
            if "/" in token:
                for real in difflib.get_close_matches(token, pool, n=2, cutoff=0.55):
                    if real not in hits:
                        hits.append(real)
            base = token.rsplit("/", 1)[-1]
            matches = difflib.get_close_matches(base, list(by_base.keys()), n=2, cutoff=0.55)
            for mk in matches:
                for real in by_base[mk]:
                    if real not in hits:
                        hits.append(real)
        if not hits:
            return ""
        return f"\nGỢI Ý TỆP GẦN GIỐNG: {', '.join(hits[:2])}"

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
            if base in ("vnpt_kit.py", "transcript.jsonl") or base.startswith("cmd_out_"):
                continue
            cleaned.append(p)
        for p in cleaned[:12]:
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
        env_line = f"- Môi trường: {self.env_hint}" if self.env_hint else ""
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
        if not env_line and not sections:
            return ""

        def render_lines() -> list[str]:
            lines = [header]
            if env_line:
                lines.append(env_line)
            for prefix, items, sep in sections:
                if items:
                    lines.append(prefix + sep.join(items))
            return lines

        # Cap dynamic sections while preserving env_line, mutations and files first.
        evict_order = [
            "- Output dài đã lưu (dùng read_file/grep/python3, KHÔNG cat): ",
            "- Click GUI gần nhất: ",
            "- Khóa pin_fact đang giữ: ",
            "- Tệp đã tạo/sửa: ",
            "- Thao tác ghi đã chạy (không lặp lại): ",
        ]
        while True:
            text = "\n".join(render_lines())
            if len(text) <= 950:
                return text
            multi = [s for s in sections if len(s[1]) > 1]
            if multi:
                # Evict lowest-priority section first (lower index in evict_order).
                target = min(multi, key=lambda s: (evict_order.index(s[0]) if s[0] in evict_order else 99, -(len(s[0]) + sum(len(x) for x in s[1]))))
                target[1].pop(0)
                continue
            non_empty = [s for s in sections if s[1]]
            if not non_empty:
                return text
            victim = min(non_empty, key=lambda s: evict_order.index(s[0]) if s[0] in evict_order else 99)
            victim[1].clear()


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

    if mode == "balanced" and last_tool_name in ("edit_file", "write_file") and consecutive_errors >= 1:
        lp = str((last_tool_args or {}).get("path", "")).lower()
        if lp.endswith(".py"):
            return models["pro"], True, False

    return models["swift"], False, False



REQUIRED_TOOL_ARGS_V4 = {
    **REQUIRED_TOOL_ARGS_V3,
    "start_job": "command",
    "kill_job": "job_id",
}
JOB_DIR = "/tmp/vnpt_jobs"
TRANSCRIPT_PATH = "/tmp/vnpt_ws/transcript.jsonl"


def _format_transcript_entry(step_idx: int, fn_name: str, args: dict[str, Any], result_text: str) -> str:
    """Serialize one tool execution as a compact single-line JSONL record for in-container lookup."""
    compact_args: dict[str, Any] = {}
    for k, v in (args or {}).items():
        if k == "content" and isinstance(v, str) and len(v) > 240:
            compact_args[k] = f"<{len(v)} chars>"
        elif isinstance(v, str) and len(v) > 400:
            compact_args[k] = v[:400] + "…"
        else:
            compact_args[k] = v
    out_clip = (
        result_text
        if len(result_text) <= 8000
        else f"{result_text[:8000]} (đã cắt 8000/{len(result_text)} ký tự)"
    )
    return json.dumps(
        {"step": step_idx, "tool": fn_name, "args": compact_args, "out": out_clip},
        ensure_ascii=False,
    )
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


def _result_gist(text: str, limit: int = 48) -> str:
    """Compact 1-line result snippet for action ledger (0 LLM tokens)."""
    lines = [ln.strip() for ln in (text or "").splitlines() if ln.strip()]
    if lines and lines[0].startswith("exit_code=") and len(lines) > 1:
        lines = lines[1:]
    s = re.sub(r"\s+", " ", " | ".join(lines[:2])).strip()
    return (s[:limit - 1] + "…") if len(s) > limit else s


def _is_truncated_v4(finish_reason: str | None, fn_name: str, args: dict[str, Any]) -> bool:
    if finish_reason == "length":
        return True
    if fn_name == "pin_fact" and bool(args.get("delete")):
        return not str(args.get("key", "")).strip()
    req = REQUIRED_TOOL_ARGS_V4.get(fn_name)
    if req and not str(args.get(req, "")).strip():
        return True
    if fn_name == "edit_file":
        raw_edits = args.get("edits")
        has_edits = isinstance(raw_edits, list) and len(raw_edits) > 0 and all(
            isinstance(e, dict) and str(e.get("target", "")) for e in raw_edits
        )
        if not has_edits and not str(args.get("target", "")):
            return True
    if fn_name == "run_parallel":
        cmds = args.get("commands")
        if not isinstance(cmds, list) or not cmds:
            return True
    return False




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
            elif action == "move":
                cmds.append(f"xdotool mousemove {int(item.get('x', 0))} {int(item.get('y', 0))}")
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
        action = str(item.get("action") or item.get("type") or "screenshot")
        payload: dict[str, Any] = {"type": action}
        if action in ("click", "double_click", "move"):
            payload["x"] = int(item.get("x", 0))
            payload["y"] = int(item.get("y", 0))
            if action != "move" and item.get("button"):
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

    async def _validate_outputs(self, env: BaseEnvironment, expected_outputs: list[str] | None = None) -> str:
        """Check JSON/CSV (including trailing blank rows)/XLSX (including uncached formulas) and expected paths in /app/output."""
        exp_json = json.dumps(expected_outputs or [], ensure_ascii=False)
        py = (
            "import csv, json, os\n"
            "root = '/app/output'\n"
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
        kwargs: dict[str, Any] = {
            "model": model,
            "messages": messages,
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
                    if overflow_counter is not None and "/tmp/cmd_out_" not in cmd:
                        overflow_counter[0] += 1
                        ov_path = f"/tmp/cmd_out_{overflow_counter[0]}.txt"
                        trunc_note = f" (đã cắt 200000/{len(body)} ký tự)" if len(body) > 200000 else ""
                        await self._upload_text(env, ov_path, body[:200000])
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
        """One-shot zero-token API discovery for web/biz-app tasks with /app/.session."""
        local_hosts = [h for h in hosts if h.endswith(".local") and "gui" not in h.lower()][:3]
        if not local_hosts:
            return ""
        hosts_json = json.dumps(local_hosts, ensure_ascii=False)
        py = (
            "import json, os, re, urllib.request\n"
            "if not os.path.exists('/app/.session'): raise SystemExit(0)\n"
            "ck = open('/app/.session', encoding='utf-8', errors='replace').read().strip()\n"
            "if not ck: raise SystemExit(0)\n"
            f"hosts = json.loads({hosts_json!r})\n"
            "hdr = {'Cookie': ck}\n"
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
            "        print(f'BASE={base} COOKIE_FILE=/app/.session METHODS={\",\".join(sorted(methods) or [\"GET\",\"POST\"])}')\n"
            "        print('ENDPOINTS=' + ', '.join(ep_list))\n"
            "        raise SystemExit(0)\n"
            "      links = sorted({m.split('#')[0] for m in re.findall(r'href=[\"\'](/[^\"\'\\s>]+)[\"\']', html) if not re.search(r'\\.(?:css|js|png|jpg|jpeg|svg|ico|woff2?|ttf)(?:\\?|$)', m, re.I)})[:25]\n"
            "      forms = sorted(set(re.findall(r'<form[^>]*action=[\"\']([^\"\'\\s>]+)[\"\']', html, re.I)))[:10]\n"
            "      if links or forms:\n"
            "        print(f'BASE={base} COOKIE_FILE=/app/.session TYPE=HTML')\n"
            "        if links: print('ROUTES=' + ', '.join(links))\n"
            "        if forms: print('FORMS=' + ', '.join(forms))\n"
            "        raise SystemExit(0)\n"
            "    except Exception: continue\n"
        )
        rc, out, _ = await self._exec(env, f"python3 -c {shlex.quote(py)}", timeout_sec=12)
        if rc != 0 or not out.strip():
            return ""
        return out.strip()[:1200]

    async def run(self, instruction: str, environment: BaseEnvironment, context: AgentContext) -> None:
        base_url = self.model_connection.resolved_base_url
        api_key = self.model_connection.api_key
        models = _pick_models(os.environ.get("VNPTAI_MODELS"), self.model_connection.model_id)
        route_mode = os.environ.get("VNPT_ROUTE_MODE", "pro").strip().lower()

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
        probe_files = _extract_probe_files(probe_raw)
        surf_probed, has_gui_api, has_x11 = _extract_probe_surfaces(probe_raw)
        active_tools = [
            t for t in TOOL_SCHEMAS
            if not (surf_probed and not has_gui_api and t.get("function", {}).get("name") == "gui_desktop")
            and not (surf_probed and not has_x11 and t.get("function", {}).get("name") == "x11_gui")
        ]
        probe_hosts = _extract_probe_hosts(probe_raw)
        file_schema = _extract_probe_schema(probe_raw)
        api_map = ""
        if probe_hosts and "session=/app/.session" in env_intro:
            api_map = await self._probe_web_apis(environment, probe_hosts)
        expected_outputs = _extract_expected_outputs(instruction)

        user_intro = (
            f"### Nhiệm vụ:\n{instruction}\n\n"
            f"### Trạng thái ban đầu `/app`:\n```\n{_truncate(ls_out, 2500)}\n```\n"
            + (f"### Khả năng container:\n{env_intro}\n" if env_intro else "")
            + (f"### Cấu trúc tệp dữ liệu:\n{file_schema}\n" if file_schema else "")
            + (f"### Bản đồ Web/API (tự dò đầu bài — dùng `vnpt_kit.HttpSession` + `get_all_pages`):\n```\n{api_map}\n```\n" if api_map else "")
            + "Đã cài sẵn `/tmp/vnpt_kit.py`. Hãy dùng `read_file` cho mọi loại tệp và ghim quy chế bằng `pin_fact`."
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
        ws_index = WorkspaceIndex(env_hint=env_hint, app_files=probe_files)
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
        unchanged_img_count = 0
        last_click_xy: tuple[int, int] | None = None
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
                if ws_index.ledger and len(messages) > 10:
                    tail_ledger = "\n".join(f"- {ln}" for ln in ws_index.ledger[-10:])[:900]
                    transient_parts.append(f"[Tóm tắt đã làm => kết quả gần nhất]:\n{tail_ledger}")
                view_messages = _build_windowed_messages(
                    messages,
                    immutable_indices=immutable_indices,
                    pinned_indices=pinned_indices,
                    ledger=ws_index.ledger,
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
                            tools=active_tools,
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
                                        tools=active_tools,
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
                        res_list = await asyncio.gather(*(
                            self._unified_read_file(
                                environment, client, models["swift"], instruction, pa, failed_pdf_paths, summary_cache,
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

                    call_sig = f"{fn_name}:{json.dumps(args, sort_keys=True, ensure_ascii=False)}"
                    recent_sigs.append(call_sig)
                    if len(recent_sigs) > 10:
                        recent_sigs.pop(0)
                    if fn_name not in ("gui_desktop", "x11_gui", "view_image", "finish", "check_jobs") and recent_sigs.count(call_sig) >= 3:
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
                        if tc.id in prefetched_reads:
                            tool_text, imgs, ok, sp, sc = prefetched_reads[tc.id]
                        else:
                            tool_text, imgs, ok, sp, sc = await self._unified_read_file(
                                environment, client, models["swift"], instruction, args, failed_pdf_paths, summary_cache,
                            )
                        total_in += sp
                        total_out += sc
                        ws_index.record_action(step_idx, f"read_file {os.path.basename(rp) or rp} => {'OK' if ok else 'ERR'}: {_result_gist(tool_text, 40)}")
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
                        elif (
                            ok
                            and len(tool_text) > 1200
                            and not ws_index.pin_keys
                            and not rp.lower().endswith(BINARY_IMAGE_EXTS)
                            and "/tmp/cmd_out_" not in rp
                            and rp != TRANSCRIPT_PATH
                        ):
                            tool_text += "\n[Gợi ý: nếu tệp chứa quy tắc/số liệu cần dùng lại, gọi pin_fact(key, fact) để không bị nén mất.]"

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
                            ws_index.record_action(step_idx, f"start_job {args.get('label') or ''} => {'OK' if ok else 'ERR'}: {_result_gist(tool_text, 34)}")

                    elif fn_name == "check_jobs":
                        jid_filter = str(args.get("job_id") or "").strip() or None
                        tlines = max(10, min(_safe_int(args.get("tail_lines"), 80), 200))
                        polled_done = await self._poll_bg_jobs(environment, bg_jobs, tail_lines=tlines)
                        for ev in polled_done:
                            ev.setdefault("done_step", step_idx)
                        items = [bg_jobs[jid_filter]] if (jid_filter and jid_filter in bg_jobs) else list(bg_jobs.values())
                        if not items:
                            tool_text = "Không có tác vụ nền nào."
                        else:
                            lines = []
                            for j in items:
                                tail_txt = j.get("tail") or ""
                                if j["status"] == "running":
                                    trc, tout, _ = await self._exec(
                                        environment,
                                        f"tail -n {tlines} {shlex.quote(j['out_path'])} 2>/dev/null || true",
                                        timeout_sec=8,
                                    )
                                    if trc == 0 and tout.strip():
                                        tail_txt = tout.strip()
                                lines.append(
                                    f"- {j['id']} ({j['label'] or 'job'}) status={j['status']} rc={j.get('rc')} log={j['out_path']} tail={tail_txt[-600:]}"
                                )
                            tool_text = "\n".join(lines)
                        ws_index.record_action(step_idx, f"check_jobs => {len(items)} job(s)")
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
                            ws_index.record_action(step_idx, f"kill_job {jid} => OK")
                            consecutive_errors = 0

                    elif fn_name == "run_parallel":
                        remaining = TASK_SOFT_BUDGET_SEC - (time.monotonic() - t0)
                        cap = 10 if finalize_mode else 45
                        tsec = _cap_timeout(args.get("timeout_sec"), remaining, default=min(40, cap), hard_cap=cap)
                        oc = [cmd_counter]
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
                            overflow_counter=oc,
                        )
                        cmd_counter = oc[0]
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
                                    trunc_tail = f" (đã cắt 200000/{len(combined)} ký tự)" if len(combined) > 200000 else ""
                                    await self._upload_text(environment, overflow_path, combined[:200000])
                                    ws_index.record_overflow(overflow_path, len(combined))
                                    combined = _truncate(combined) + f"\n(Bản đầy đủ{trunc_tail} tại {overflow_path} — dùng `read_file`/`query`, KHÔNG `cat`.)"
                            tool_text = f"exit_code={rc}\n{combined.strip() or '(empty output)'}"
                            soft_api_err = _is_soft_html_or_api_error(rc, combined)
                            cmd_l = cmd.lower()
                            is_fnf = "filenotfounderror" in combined.lower() or "no such file or directory" in combined.lower()
                            if (rc == 0 and any(tok in cmd_l for tok in (">", "-o ", "--output", "tee ", "open(", "write_text", "write_bytes", "to_excel", "to_csv", "cp ", "mv ", "pdftoppm", "save("))) or is_fnf:
                                _, ls_out, _ = await self._exec(
                                    environment,
                                    "find /app/output -type f -printf '%T@ %p\\n' 2>/dev/null | sort -rn | head -n 6 | cut -d' ' -f2-; find /tmp -maxdepth 2 -type f -printf '%T@ %p\\n' 2>/dev/null | sort -rn | head -n 8 | cut -d' ' -f2-",
                                    timeout_sec=5,
                                )
                                real_paths = [ln for ln in (ls_out or "").splitlines() if ln.strip()]
                                ws_index.sync_real_files(real_paths, step_idx)
                                if is_fnf:
                                    tool_text += ws_index.file_hint()
                                    tool_text += ws_index.suggest_similar_paths(combined)
                            ws_index.record_action(step_idx, f"bash rc={rc} {cmd[:30]} => {_result_gist(combined, 42)}")
                            tool_text += _timeout_hint(cmd_l, rc)
                            tool_text += _error_hint(combined)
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
                                ws_index.record_action(step_idx, f"write_file {p} ({nbytes}B)")
                                _bname = os.path.basename(p)
                                recent_sigs[:] = [s for s in recent_sigs if p not in s and (len(_bname) < 4 or _bname not in s)]
                                syn_err = _check_py_syntax(p, content)
                                if syn_err:
                                    tool_text = f"WROTE {p} {nbytes}B\n{syn_err}"
                                    consecutive_errors += 1
                                else:
                                    tool_text = f"WROTE {p} {nbytes}B"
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
                        if await self._is_protected_in_container(environment, p):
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
                        p = str(args.get("path", ""))
                        data_url, info = await self._read_image_data_url(environment, p, max_dim=_safe_int(args.get("max_dim"), 1280))
                        tool_text = info
                        if data_url:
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
                                "Đừng gọi lại `gui_desktop` — hãy dùng `run_bash` / HTTP API (`vnpt_kit.HttpSession`)."
                            )
                            ws_index.record_action(step_idx, "gui_desktop blocked (no gui_token)")
                            consecutive_errors += 1
                            noise_this = True
                        else:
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
                        if surf_probed and not has_x11:
                            tool_text = (
                                "KHÔNG CÓ `x11_gui` trong container này (biến môi trường `DISPLAY` trống khi dò đầu bài). "
                                "Đừng gọi lại `x11_gui` — hãy dùng `run_bash` / HTTP API (`vnpt_kit.HttpSession`)."
                            )
                            ws_index.record_action(step_idx, "x11_gui blocked (no DISPLAY)")
                            consecutive_errors += 1
                            noise_this = True
                            traj_obs.append({"content": tool_text})
                            messages.append({"role": "tool", "tool_call_id": tc.id, "content": tool_text})
                            noise_indices.add(len(messages) - 1)
                            continue
                        cur_xy = (int(args["x"]), int(args["y"])) if str(args.get("action") or "") in ("click", "double_click") and "x" in args and "y" in args else None
                        if (
                            cur_xy is not None
                            and last_click_xy is not None
                            and unchanged_img_count >= 3
                            and abs(cur_xy[0] - last_click_xy[0]) <= 15
                            and abs(cur_xy[1] - last_click_xy[1]) <= 15
                        ):
                            tool_text = (
                                f"CHẶN CLICK LẶP X11: ảnh không đổi sau {unchanged_img_count} thao tác quanh {last_click_xy} (±15px). "
                                "Hãy dùng phím mũi tên/PageDown/Tab/Enter, cuộn, hoặc kiểm tra cửa sổ đang active (`xdotool getactivewindow`)."
                            )
                            escalate_next = True
                            consecutive_errors += 1
                            traj_obs.append({"content": tool_text})
                            messages.append({"role": "tool", "tool_call_id": tc.id, "content": tool_text})
                            continue
                        ws_index.record_gui_click(step_idx, args)
                        rem_x11 = max(5.0, TASK_SOFT_BUDGET_SEC - (time.monotonic() - t0))
                        cap_x11 = min(15.0 if finalize_mode else 30.0, rem_x11)
                        try:
                            tool_text, data_url = await asyncio.wait_for(self._run_x11_gui(environment, args), timeout=cap_x11)
                        except asyncio.TimeoutError:
                            tool_text, data_url = f"x11_gui lỗi (rc=124): Quá thời gian chờ ({int(cap_x11)}s)", None
                        if data_url:
                            is_action = bool(args.get("actions")) or str(args.get("action") or "screenshot") != "screenshot"
                            img_sig = f"{len(data_url)}:{data_url[-64:]}"
                            if img_sig == last_gui_img_sig and is_action:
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
                            if is_action and img_sig == last_gui_img_sig:
                                unchanged_img_count += 1
                                if call_sig == last_gui_sig:
                                    gui_stuck_count += 1
                                if unchanged_img_count >= 2 or gui_stuck_count >= 2:
                                    tool_text += (
                                        f"\nCẢNH BÁO: Màn hình X11 KHÔNG ĐỔI qua {unchanged_img_count} thao tác liên tiếp "
                                        "(kể cả lệch tọa độ nhẹ). Hãy đổi sang cuộn, phím Tab/Enter/PageDown hoặc kiểm tra vùng click."
                                    )
                                    escalate_next = True
                            else:
                                unchanged_img_count = 0
                                gui_stuck_count = 0
                            if cur_xy is not None:
                                last_click_xy = cur_xy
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
                            out_check = await self._validate_outputs(environment, expected_outputs=expected_outputs)
                            if (still_running and not finalize_mode) or changed or "ISSUES:" in out_check:
                                tool_text = (
                                    f"CẢNH BÁO TỰ KIỂM TRA TRƯỚC KHI FINISH:\n"
                                    f"- Tác vụ nền còn chạy: {', '.join(still_running) if still_running else 'không'}\n"
                                    f"- Tệp gốc bị đổi/xóa: {changed[:10] if changed else 'không'}\n"
                                    f"- Kiểm tra `/app/output`: {out_check}\n"
                                    "Hãy chờ/dừng tác vụ nền hoặc khắc phục lỗi trước khi gọi `finish` lần nữa."
                                )
                                ws_index.record_action(step_idx, f"finish => REJECTED ({_result_gist(out_check, 36)})")
                                escalate_next = True
                                pro_cooldown = 4
                            elif active_model != models["pro"] and step_idx <= MAX_STEPS - 4 and remaining >= 45:
                                pro_finish_bounces += 1
                                tool_text = f"Kiểm tra tệp ĐẠT ({out_check}). Chuyển sang `v-pro` rà soát lần cuối trước khi chốt."
                                ws_index.record_action(step_idx, "finish => bounce v-pro review")
                                escalate_next = True
                                pro_cooldown = 4
                            else:
                                tool_text = f"Tự kiểm tra ĐẠT (dữ liệu gốc nguyên vẹn). {out_check}. Kết thúc: {summary}"
                                ws_index.record_action(step_idx, "finish => ACCEPTED")
                                should_finish = True
                        elif (
                            active_model != models["pro"]
                            and pro_finish_bounces < 2
                            and step_idx <= MAX_STEPS - 4
                            and remaining >= 45
                        ):
                            pro_finish_bounces += 1
                            out_check = await self._validate_outputs(environment, expected_outputs=expected_outputs)
                            tool_text = (
                                f"Chưa thể chốt từ `{active_model}`. Chuyển sang `v-pro` kiểm tra phân trang/quy chế và `/app/output` ({out_check}) trước khi chấp nhận `finish`."
                            )
                            ws_index.record_action(step_idx, "finish => bounce v-pro")
                            escalate_next = True
                            pro_cooldown = 4
                        else:
                            tool_text = f"Đã chấp nhận kết thúc: {summary}"
                            ws_index.record_action(step_idx, "finish => ACCEPTED")
                            should_finish = True
                    else:
                        tool_text = f"Công cụ không hợp lệ: {fn_name}"
                        consecutive_errors += 1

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

                for label, data_url in pending_images:
                    messages.append({
                        "role": "user",
                        "content": [
                            {"type": "text", "text": f"Ảnh từ `{label}`:"},
                            {"type": "image_url", "image_url": {"url": data_url}},
                        ],
                    })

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
                        prefix = "mkdir -p /tmp/vnpt_ws && " if b_idx == 0 else ""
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

