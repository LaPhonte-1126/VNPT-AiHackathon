"""VNPT AI Hackathon 2026 Track 2 harness v4 — unified smart read_file, reusable toolkit, and resource-aware async jobs.

Builds directly on v3.2.1 without modifying agent_v2.py or agent_v3.py:
1. Unified `read_file` for text/code/JSON/CSV, Excel (.xlsx/.xls), PDF (.pdf with auto OCR fallback),
   and images (.png/.jpg/.webp/.gif) plus optional `query` search and LLM `summarize=True` (no regex heuristic).
2. Reusable `/tmp/vnpt_kit.py` toolkit installed once per container (0 LLM tokens).
3. Resource-aware background jobs (`start_job`, `check_jobs`, `kill_job`) gated by real CPU/RAM (/proc/meminfo),
   with automatic delivery of newly finished job results into the next turn (no polling loops).
4. Resource-aware `run_parallel` for running 2–4 independent read/check commands concurrently in 1 turn.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import random
import re
import shlex
import time
import uuid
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
    PROTECTED_DIRS,
    RATE_LIMIT_BACKOFF_SEC,
    SCHEMA_CMD_KEYWORDS,
    STEP_WARN_AT,
    TASK_SOFT_BUDGET_SEC,
    _compact_messages,
    _estimate_chars,
    _pick_models,
    _strip_last_image,
    _truncate,
)
from .agent_v3 import (
    CHECKPOINT_STEPS,
    FINALIZE_RESERVE_SEC,
    FINALIZE_STEP_AT,
    PDF_EXTRACT_KEYWORDS,
    REQUIRED_TOOL_ARGS_V3,
    VNPTBuilderAgentV3,
    WorkspaceIndex,
    _attach_index_block,
    _cap_timeout,
    _checkpoint_prompt,
    _extract_pdf_paths,
    _is_soft_html_or_api_error,
    _mutation_fingerprint,
    _safe_int,
    _select_route_v3,
    _should_block_pdf_retry,
    _timeout_hint,
)
from .helpers_v4 import (
    VNPT_KIT_PY,
    build_docx_inspect_py,
    build_excel_inspect_py,
    build_text_query_py,
    build_text_read_py,
    can_spawn_job,
    format_job_notifications,
    parse_resource_probe,
)
from .tools_v4 import SYSTEM_PROMPT_V4, TOOL_SCHEMAS_V4
from .trajectory import TrajectoryWriter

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
        return "4.2.0"

    async def _run_gui_desktop(self, env: BaseEnvironment, args: dict[str, Any]) -> tuple[str, str | None]:
        """Override gui_desktop to match strict gui.local:8000 schema (scroll: x,y,dy; key: keys list)."""
        action = str(args.get("action", "screenshot"))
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
            raw_keys = args.get("keys")
            if isinstance(raw_keys, list) and raw_keys:
                payload["keys"] = [str(k) for k in raw_keys if str(k).strip()]
            else:
                key_str = str(args.get("key") or raw_keys or "").strip()
                payload["keys"] = [k.strip() for k in key_str.split("+") if k.strip()] if "+" in key_str else ([key_str] if key_str else [])
        elif action == "scroll":
            dy_val = int(args.get("dy", -3))
            payload.update({
                "x": int(args.get("x", 640)),
                "y": int(args.get("y", 360)),
                "dy": dy_val if dy_val != 0 else -3,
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
        if take_shot or action == "screenshot":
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
            "      try: json.load(open(p, encoding='utf-8'))\n"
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
        mlines = max(1, min(_safe_int(args.get("max_lines"), 200), 500))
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
        summary_cache: dict[tuple[str, int, str, str], str] = {}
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
                send_messages = _attach_index_block(messages, "\n\n".join(transient_parts))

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
                    rem_after = TASK_SOFT_BUDGET_SEC - (time.monotonic() - t0)
                    if rem_after >= 55.0 and active_model != models["swift"]:
                        active_model = models["swift"]
                        try:
                            resp = await asyncio.wait_for(
                                self._call_llm_v4(
                                    client,
                                    active_model,
                                    send_messages,
                                    use_pro_effort=False,
                                    force_tool=force_tool,
                                    pinned_indices=pinned_indices,
                                ),
                                timeout=min(40.0, rem_after),
                            )
                        except asyncio.TimeoutError:
                            traj.add_step(
                                source="system",
                                message=f"LLM timeout ({int(llm_cap)}s + swift fallback) ở bước {step_idx} — dừng an toàn.",
                            )
                            break
                    else:
                        traj.add_step(
                            source="system",
                            message=f"LLM call timeout ({int(llm_cap)}s) ở bước {step_idx} — dừng an toàn để tránh vượt trần 600s.",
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
                        tool_text, imgs, ok, sp, sc = await self._unified_read_file(
                            environment, client, models["swift"], instruction, args, failed_pdf_paths, summary_cache,
                        )
                        total_in += sp
                        total_out += sc
                        for lbl, du in imgs:
                            pending_images.append((lbl, du))
                            saw_image_next = True
                        consecutive_errors = 0 if ok else consecutive_errors + 1
                        if ok and (bool(args.get("summarize")) or any(kw in str(args.get("path", "")).lower() for kw in POLICY_KEYWORDS)):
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
                            if img_sig == last_gui_img_sig and str(args.get("action") or "screenshot") != "screenshot":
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
                            if img_sig == last_gui_img_sig and str(args.get("action") or "screenshot") != "screenshot":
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
                        if not finish_audit_used:
                            finish_audit_used = True
                            still_running = [f"{j['id']}({j['label'] or 'job'})" for j in bg_jobs.values() if j["status"] == "running"]
                            now_hashes = await self._snapshot_hashes(environment)
                            changed = [k for k, v in initial_hashes.items() if now_hashes.get(k) != v]
                            out_check = await self._validate_outputs(environment)
                            remaining = TASK_SOFT_BUDGET_SEC - (time.monotonic() - t0)
                            if (still_running and not finalize_mode) or changed or "ISSUES:" in out_check:
                                tool_text = (
                                    f"CẢNH BÁO TỰ KIỂM TRA TRƯỚC KHI FINISH:\n"
                                    f"- Tác vụ nền còn chạy: {', '.join(still_running) if still_running else 'không'}\n"
                                    f"- Tệp gốc bị đổi/xóa: {changed[:10] if changed else 'không'}\n"
                                    f"- Kiểm tra `/app/output`: {out_check}\n"
                                    "Hãy chờ/dừng tác vụ nền hoặc khắc phục lỗi trước khi gọi `finish` lần nữa."
                                )
                                escalate_next = True
                            elif active_model != models["pro"] and step_idx <= MAX_STEPS - 8 and remaining >= 75:
                                tool_text = f"Kiểm tra tệp ĐẠT ({out_check}). Chuyển sang `v-pro` rà soát lần cuối trước khi chốt."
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
            try:
                await self._cleanup_bg_jobs(environment, bg_jobs)
            except Exception:
                pass
            await client.close()
            context.n_input_tokens = total_in
            context.n_output_tokens = total_out
            traj.flush()
