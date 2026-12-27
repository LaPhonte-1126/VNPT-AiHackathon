"""Tool schemas, safety guards, and flat dispatch for VNPT tasks."""
from __future__ import annotations

import asyncio
import json
import os
import shlex
from dataclasses import dataclass
from typing import Any, Awaitable, Callable

from .context import StateCard
from .gui import GuiState, execute_gui, read_image_data_url
from .vision import extract_vision_batch


PROTECTED_DIRS = ("/app/files", "/app/du_lieu_cu", "/app/backup")


@dataclass
class RunCtx:
    env: Any
    client: Any
    models: dict[str, str]
    exec_fn: Callable[..., Awaitable[tuple[int, str, str]]]
    upload_text_fn: Callable[[str, str], Awaitable[None]]
    read_bytes_fn: Callable[[str], Awaitable[bytes | None] | bytes | None]
    gui_backend: str
    x11_display: str
    state: StateCard
    gui_state: GuiState
    initial_hashes: dict[str, str]
    remaining_sec: float
    writes_line_count: int = 0
    finish_warned_zero_write: bool = False
    last_prompt_tokens: int = 0
    last_completion_tokens: int = 0
    saw_rate_limit: bool = False
    has_web: bool = False


@dataclass
class ToolResult:
    text: str
    image_url: str | None = None
    ok: bool = True
    mut_2xx: int = 0
    done: bool = False
    is_ocr: bool = False
    is_pin: bool = False
    is_image: bool = False


def _fn(name: str, desc: str, properties: dict, required: list[str] | None = None) -> dict:
    return {"type": "function", "function": {"name": name, "description": desc,
            "parameters": {"type": "object", "properties": properties,
                           "required": required or []}}}


def build_tool_schemas(*, has_gui: bool) -> list[dict]:
    tools = [
        _fn("run_bash", "Chạy shell trong /app.", {
            "command": {"type": "string"}, "timeout_sec": {"type": "integer", "default": 60}},
            ["command"]),
        _fn("exec_python", "Chạy Python, tự đồng bộ writes 2xx và /app/output.", {
            "code": {"type": "string"}, "timeout_sec": {"type": "integer", "default": 45}},
            ["code"]),
        _fn("read_file", "Đọc text, JSON, CSV, XLSX, PDF hoặc DOCX.", {
            "path": {"type": "string"}, "start_line": {"type": "integer"},
            "end_line": {"type": "integer"}, "sheet": {"type": "string"}},
            ["path"]),
        _fn("write_file", "Ghi tệp UTF-8.", {
            "path": {"type": "string"}, "content": {"type": "string"}},
            ["path", "content"]),
        _fn("edit_file", "Tìm và thay văn bản.", {
            "path": {"type": "string"}, "target": {"type": "string"},
            "replacement": {"type": "string"}},
            ["path", "target", "replacement"]),
        _fn("view_image", "Xem ảnh hoặc crop, crop tối thiểu 28px.", {
            "path": {"type": "string"}, "crop": {"type": "object"},
            "max_dim": {"type": "integer", "default": 1280}},
            ["path"]),
        _fn("extract_vision", "OCR ảnh/PDF trực tiếp; lưu /tmp/work/ocr/*.txt.", {
            "paths": {"type": "array", "items": {"type": "string"}},
            "prompt": {"type": "string"}, "high_precision": {"type": "boolean", "default": False}},
            ["paths"]),
        _fn("pin_fact", "Ghim một sự kiện nghiệp vụ.", {
            "key": {"type": "string"}, "fact": {"type": "string"}},
            ["key", "fact"]),
        _fn("finish", "Kết thúc khi đã kiểm chứng.", {"summary": {"type": "string"}}, ["summary"]),
    ]
    if has_gui:
        tools.insert(7, _fn("gui_act", "Thực thi desktop; actions dùng type và scroll dùng dy!=0.", {
            "actions": {"type": "array", "items": {"type": "object"}},
            "take_screenshot": {"type": "boolean", "default": True}},
            ["actions"]))
    return tools


def build_system_prompt(has_gui: bool = False, has_web: bool = False) -> str:
    """Fixed short core system prompt (prefix-cache friendly); surface skills go into messages[1]."""
    del has_gui, has_web
    return (
        "Làm việc dựa trên bằng chứng thật, không suy đoán. "
        "Gom các bước đọc/xử lý/kiểm tra độc lập vào 1 lần `exec_python` (chạy `/tmp/solve.py`, đã có sẵn `sys.path.insert(0, '/tmp')` và 11 thư viện phổ biến). "
        "Dữ liệu gốc trong `/app/files`, `/app/du_lieu_cu`, `/app/backup` chỉ được đọc, tuyệt đối không sửa/xóa. "
        "Luôn xác minh kết quả thực tế (tệp `/app/output` và số lần ghi DB/API thành công) trước khi gọi `finish`."
    )


def build_surface_skills(*, has_web: bool, gui_backend: str, probe_text: str, instruction: str) -> str:
    """Compact separate instructions loaded only for surfaces relevant to this task."""
    blob = (probe_text + " " + instruction).lower()
    blocks: list[str] = []
    if has_web or any(k in blob for k in ("http://", "https://", "api", "session", "portal", "web")):
        blocks.append(
            "[SKILL: WEB/API] Dùng `vnpt_kit.HttpSession.from_session_file('/app/.session')` "
            "(hoặc `curl -H \"Cookie: $(cat /app/.session)\"`, KHÔNG dùng `-b /app/.session`). "
            "Tải PDF/XLSX/ảnh bằng `download`/`get_bytes` (không dùng `get`). "
            "Kiểm `discover_write_endpoints`/`http_forms` trước khi đoán endpoint ghi; "
            "`get_all_pages` tự phân trang; `save_plan`/`apply_plan` quản lý danh sách mục ghi; "
            "đọc lại trạng thái thật sau khi ghi 2xx."
        )
    if any(ext in blob for ext in (".xlsx", ".xls", ".csv", ".docx", ".xml", ".json", ".log")):
        blocks.append(
            "[SKILL: FILES/VN] Đọc XLSX qua `vnpt_kit.read_xlsx_sheets(path)` trả "
            "`{sheet: {max_row, max_col, cells, formulas, merged_cells}}`; "
            "đọc dạng dòng qua `read_table(path)`; sửa ô giữ định dạng qua `update_xlsx_cells` + `recalc_xlsx`. "
            "Số/ngày/mã hóa tiếng Việt dùng `parse_vn_number`, `parse_vn_date`, `decode_vn_bytes`, `match_vn_entity`."
        )
    if any(ext in blob for ext in (".pdf", ".png", ".jpg", ".jpeg", "ocr", "scan", "chứng từ", "hóa đơn")):
        blocks.append(
            "[SKILL: OCR/PDF] PDF có text dùng `vnpt_kit.read_pdf(path)`. "
            "PDF scan hoặc nhiều ảnh gọi trực tiếp tool `extract_vision(paths=[...])` (KHÔNG nằm trong `vnpt_kit`); "
            "chỉ bật `high_precision=True` khi chữ viết tay/mờ/con dấu; "
            "kết quả lưu ở `/tmp/work/ocr/*.txt` kèm `vnpt_kit.ocr_index()`."
        )
    if gui_backend:
        mode_note = "HTTP `gui.local:8000`" if gui_backend == "gui_api" else "X11 `xdotool`"
        blocks.append(
            f"[SKILL: GUI ({mode_note})] Dùng `gui_act(actions=[...])`; mỗi phần tử trong `actions` bắt buộc dùng `\"type\"` "
            "(không dùng `\"action\"`), `scroll` đặt `dy != 0`, `key` dùng mảng `\"keys\"`. "
            "Gộp nhiều thao tác chắc chắn vào 1 mảng `actions`; mở menu/dropdown và chọn mục trong cùng 1 lượt; "
            "nhìn ảnh lưới 100px và xác minh trạng thái UI/DB thật sau khi lưu/duyệt."
        )
    return "\n".join(blocks)


def _path_protected(path: str) -> bool:
    normalized = os.path.normpath(str(path).replace("\\", "/")).replace("\\", "/")
    return any(normalized == root or normalized.startswith(root + "/") for root in PROTECTED_DIRS)


def _targets_protected_write(name: str, text: str) -> bool:
    """Block obvious mutations/deletions of PROTECTED_DIRS without blocking read access."""
    compact = text.replace("\\", "/")
    hit_roots = [root for root in PROTECTED_DIRS if root in compact]
    if not hit_roots:
        return False
    low = compact.lower()
    if name == "run_bash":
        write_ops = ("rm ", "rm\t", "mv ", "unlink ", "truncate ", "sed -i", "tee ", "chmod ", "chown ")
        if any(op in low for op in write_ops):
            return True
        if any((">" + r) in low or ("> " + r) in low or (">>" + r) in low or (">> " + r) in low for r in hit_roots):
            return True
        return False
    # exec_python: allow open(p, 'r') / read_pdf / read_xlsx_sheets; block destructive calls referencing protected dirs
    py_writes = ("os.remove", "os.unlink", "os.rename", "os.replace", "shutil.rmtree", "shutil.move", "write_bytes(", "write_text(")
    if any(op in low for op in py_writes):
        return True
    for mode in ("'w'", '"w"', "'wb'", '"wb"', "'a'", '"a"', "'ab'", '"ab"', "'x'", '"x"', "'r+'", '"r+"'):
        if mode in low and "open(" in low:
            return True
    return False


def _blocks_xvfb(text: str) -> bool:
    active = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))
    lowered = active.lower()
    return ("pkill" in lowered or "killall" in lowered) and "xvfb" in lowered


def _guard(name: str, args: dict) -> str:
    if name in ("run_bash", "exec_python"):
        text = str(args.get("command", "") or args.get("code", ""))
        if _targets_protected_write(name, text):
            return "Chặn: không được ghi/xóa/cập nhật trong PROTECTED_DIRS (/app/files, /app/du_lieu_cu, /app/backup)."
    if name in ("write_file", "edit_file"):
        text = str(args.get("path", ""))
        if _path_protected(text):
            return "Chặn: không được ghi/xóa/cập nhật trong PROTECTED_DIRS (/app/files, /app/du_lieu_cu, /app/backup)."
    if name in ("run_bash", "exec_python"):
        code = str(args.get("command", "") or args.get("code", ""))
        if _blocks_xvfb(code):
            return "Chặn: không được dừng hoặc kill Xvfb."
    if name == "run_bash":
        command = str(args.get("command", ""))
        if "-b /app/.session" in command or "--cookie /app/.session" in command:
            return 'Cookie hint: dùng curl -H "Cookie: $(cat /app/.session)" hoặc vnpt_kit.HttpSession.from_session_file("/app/.session").'
    return ""


async def _run_bash(args: dict, ctx: RunCtx) -> ToolResult:
    guard = _guard("run_bash", args)
    if guard:
        return ToolResult(guard, ok=False)
    timeout = max(5, min(int(args.get("timeout_sec", 60)), 180))
    rc, out, err = await ctx.exec_fn(str(args["command"]), timeout)
    return ToolResult((out or err).strip() or f"exit_code={rc}", ok=rc == 0)


async def _exec_python(args: dict, ctx: RunCtx) -> ToolResult:
    guard = _guard("exec_python", args)
    if guard:
        return ToolResult(guard, ok=False)
    code = str(args["code"])
    await ctx.upload_text_fn("/tmp/solve.py", "import sys\nsys.path.insert(0, '/tmp')\n" + code)
    timeout = max(5, min(int(args.get("timeout_sec", 45)), 180))
    rc, out, err = await ctx.exec_fn("python3 /tmp/solve.py", timeout)
    sync_code = (
        "import json,glob,os\n"
        "n=0\n"
        "try:\n"
        " with open('/tmp/work/writes.jsonl','r',encoding='utf-8') as f:\n"
        "  for x in f:\n"
        "   if not x.strip(): continue\n"
        "   r=json.loads(x)\n"
        "   if r.get('ok') is not False and 200 <= int(r.get('status',0)) < 300: n+=1\n"
        "except (OSError,ValueError,json.JSONDecodeError): pass\n"
        "outs=sorted(p for p in glob.glob('/app/output/**/*',recursive=True) if os.path.isfile(p))\n"
        "print(json.dumps({'writes':n,'output':outs}))"
    )
    s_rc, sync_out, _ = await ctx.exec_fn("python3 -c " + shlex.quote(sync_code), 15)
    if s_rc == 0 and sync_out.strip():
        payload = json.loads(sync_out.strip().splitlines()[-1])
        ctx.state.writes_2xx = int(payload.get("writes", 0))
        ctx.state.output_files = sorted(payload.get("output", []))
    text = "\n".join(part for part in (out.strip(), err.strip()) if part) or f"exit_code={rc}"
    return ToolResult(text, ok=rc == 0, mut_2xx=ctx.state.writes_2xx)


async def _read_file(args: dict, ctx: RunCtx) -> ToolResult:
    guard = _guard("read_file", args)
    if guard:
        return ToolResult(guard, ok=False)
    path = str(args["path"])
    start, end = int(args.get("start_line", 1)), int(args.get("end_line", 800))
    if path.lower().endswith(".xlsx"):
        code = "import json,vnpt_kit; print(json.dumps(vnpt_kit.read_xlsx_sheets(" + repr(path) + "),ensure_ascii=False,default=str))"
    elif path.lower().endswith(".pdf"):
        code = "import vnpt_kit; print(vnpt_kit.read_pdf(" + repr(path) + "))"
    elif path.lower().endswith(".docx"):
        code = "import vnpt_kit; print('\\n'.join(vnpt_kit.read_docx(" + repr(path) + ")))"
    else:
        code = (
            "p=" + repr(path) + "; lines=open(p,'r',encoding='utf-8',errors='replace').read().splitlines(); "
            "print('\\n'.join(lines[max(0," + str(start - 1) + "):" + str(end) + "]))"
        )
    await ctx.upload_text_fn("/tmp/readtool.py", "import sys\nsys.path.insert(0,'/tmp')\n" + code)
    rc, out, err = await ctx.exec_fn("python3 /tmp/readtool.py", 60)
    return ToolResult((out or err).strip() or f"exit_code={rc}", ok=rc == 0)


async def _write_file(args: dict, ctx: RunCtx) -> ToolResult:
    guard = _guard("write_file", args)
    if guard:
        return ToolResult(guard, ok=False)
    path = str(args["path"])
    await ctx.upload_text_fn(path, str(args["content"]))
    ctx.state.output_files = sorted(set(ctx.state.output_files + ([path] if path.startswith("/app/output") else [])))
    return ToolResult(f"đã ghi {path}", ok=True)


async def _edit_file(args: dict, ctx: RunCtx) -> ToolResult:
    guard = _guard("edit_file", args)
    if guard:
        return ToolResult(guard, ok=False)
    path, target, replacement = str(args["path"]), str(args["target"]), str(args["replacement"])
    code = "p=" + repr(path) + ";s=open(p,encoding='utf-8').read(); "
    code += "assert " + repr(target) + " in s, 'target không tìm thấy'; "
    code += "open(p,'w',encoding='utf-8').write(s.replace(" + repr(target) + "," + repr(replacement) + ",1))"
    await ctx.upload_text_fn("/tmp/edittool.py", code)
    rc, out, err = await ctx.exec_fn("python3 /tmp/edittool.py", 30)
    return ToolResult((out or err).strip() or f"đã sửa {path}", ok=rc == 0)


async def _view_image(args: dict, ctx: RunCtx) -> ToolResult:
    raw = ctx.read_bytes_fn(str(args["path"]))
    raw = await raw if hasattr(raw, "__await__") else raw
    if not raw:
        return ToolResult("không đọc được ảnh", ok=False)
    url, info, size = read_image_data_url(raw, max_dim=int(args.get("max_dim", 1280)),
                                           crop=args.get("crop"))
    return ToolResult(info + f" size={size}", image_url=url, ok=url is not None, is_image=url is not None)


async def _extract_vision(args: dict, ctx: RunCtx) -> ToolResult:
    summary, pt, ct, saw = await extract_vision_batch(
        ctx.client, ctx.models, ctx.exec_fn, ctx.upload_text_fn, ctx.read_bytes_fn,
        [str(p) for p in args["paths"]],
        prompt=str(args.get("prompt", "")),
        high_precision=bool(args.get("high_precision", False)),
        remaining_sec=ctx.remaining_sec,
    )
    ctx.last_prompt_tokens += pt
    ctx.last_completion_tokens += ct
    ctx.saw_rate_limit = ctx.saw_rate_limit or saw
    ocr_files = [
        f"/tmp/work/ocr/{os.path.basename(path)}"
        for path in args["paths"]
    ]
    ctx.state.ocr_files = list(dict.fromkeys(ctx.state.ocr_files + ocr_files))
    return ToolResult(summary, ok=bool(summary), is_ocr=True)


async def _gui_act(args: dict, ctx: RunCtx) -> ToolResult:
    text, url, changed, ok = await execute_gui(
        ctx.exec_fn, ctx.read_bytes_fn, ctx.gui_backend, args, ctx.gui_state,
        display=ctx.x11_display, take_screenshot=bool(args.get("take_screenshot", True)),
    )
    mut = ctx.gui_state.writes
    ctx.state.writes_2xx += mut
    ctx.gui_state.writes = 0
    return ToolResult(text, image_url=url, ok=ok, mut_2xx=mut,
                      is_image=url is not None)


async def _pin_fact(args: dict, ctx: RunCtx) -> ToolResult:
    key = str(args.get("key", "")).strip()
    fact = str(args.get("fact", "")).strip()
    if not key or not fact or fact in ("(đã ghim)", "đã ghim"):
        return ToolResult("pin_fact bị từ chối: key/fact rỗng hoặc placeholder.", ok=False)
    ctx.state.pinned[key[:120]] = fact[:1200]
    return ToolResult(f"đã ghim {key}", ok=True, is_pin=True)


async def _finish(args: dict, ctx: RunCtx) -> ToolResult:
    del args
    py = (
        "import hashlib,json,os\n"
        "roots="+repr(PROTECTED_DIRS)+"\n"
        "out={}\n"
        "for r in roots:\n"
        " if os.path.isdir(r):\n"
        "  for dp,_,fs in os.walk(r):\n"
        "   for f in fs:\n"
        "    p=os.path.join(dp,f)\n"
        "    try: out[p]=hashlib.sha256(open(p,'rb').read()).hexdigest()\n"
        "    except OSError: pass\n"
        "print(json.dumps(out))"
    )
    rc, out, _ = await ctx.exec_fn("python3 -c " + shlex.quote(py), 30)
    if rc == 0:
        current = json.loads(out.strip().splitlines()[-1])
        if current != ctx.initial_hashes:
            return ToolResult("finish bị chặn: protected-dir hashes đã thay đổi.", ok=False)
    if (ctx.gui_backend or ctx.has_web) and ctx.state.writes_2xx == 0:
        if not ctx.finish_warned_zero_write and ctx.remaining_sec >= 45:
            ctx.finish_warned_zero_write = True
            output = ", ".join(ctx.state.output_files) if ctx.state.output_files else "(không có)"
            return ToolResult(
                f"[Trạng thái: writes_2xx=0, output={output}] Chưa ghi nhận mutation 2xx; kiểm tra lại hoặc thực hiện/lưu kết quả trước finish.",
                ok=True,
            )
    return ToolResult("đã hoàn thành", ok=True, done=True)


TOOL_HANDLERS = {
    "run_bash": _run_bash,
    "exec_python": _exec_python,
    "read_file": _read_file,
    "write_file": _write_file,
    "edit_file": _edit_file,
    "view_image": _view_image,
    "extract_vision": _extract_vision,
    "gui_act": _gui_act,
    "pin_fact": _pin_fact,
    "finish": _finish,
}


async def dispatch_tool(name: str, args: dict, ctx: RunCtx) -> ToolResult:
    handler = TOOL_HANDLERS.get(name)
    if handler is None:
        return ToolResult(f"tool không hỗ trợ: {name}", ok=False)
    try:
        return await handler(args, ctx)
    except (asyncio.TimeoutError, OSError, ValueError, json.JSONDecodeError) as exc:
        return ToolResult(f"{type(exc).__name__}: {exc}", ok=False)
