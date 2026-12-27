"""Tool schemas and system prompt for VNPT Track 2 harness."""
from __future__ import annotations

_BASE_TOOL_SCHEMAS: list[dict] = [
    {
        "type": "function",
        "function": {
            "name": "exec_python",
            "description": "Chạy Python với `vnpt_kit`.",
            "parameters": {
                "type": "object",
                "properties": {
                    "code": {"type": "string", "description": "Mã nguồn."},
                    "save_as": {"type": "string", "default": "/tmp/solve.py", "description": "Tệp tạm."},
                    "timeout_sec": {"type": "integer", "default": 45, "description": "Giây."},
                },
                "required": ["code"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "extract_vision",
            "description": "OCR ảnh/PDF; lưu `/tmp/work/ocr/`.",
            "parameters": {
                "type": "object",
                "properties": {
                    "paths": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Ảnh/PDF cần OCR.",
                    },
                    "prompt": {"type": "string", "description": "Mục cần trích."},
                    "page_start": {"type": "integer", "default": 1, "description": "Trang đầu."},
                    "page_end": {"type": "integer", "default": 8, "description": "Trang cuối."},
                    "high_precision": {"type": "boolean", "default": False, "description": "True khi dấu/chữ khó."},
                    "force_reocr": {"type": "boolean", "default": False, "description": "True để OCR lại."},
                },
                "required": ["paths"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "run_bash",
            "description": "Chạy bash tại `/app`.",
            "parameters": {
                "type": "object",
                "properties": {
                    "command": {"type": "string", "description": "Lệnh bash."},
                    "timeout_sec": {"type": "integer", "default": 60},
                },
                "required": ["command"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_file",
            "description": "Đọc tệp, PDF và ảnh.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Tệp cần đọc."},
                    "start_line": {"type": "integer", "description": "Dòng đầu."},
                    "max_lines": {"type": "integer", "description": "Tối đa 800."},
                    "sheet": {"type": "string", "description": "Sheet."},
                    "page_start": {"type": "integer", "description": "Trang đầu."},
                    "page_end": {"type": "integer", "description": "Trang cuối."},
                    "query": {"type": "string", "description": "Từ khóa."},
                    "summarize": {
                        "type": "boolean",
                        "description": "Tóm tắt bằng LLM.",
                    },
                },
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "write_file",
            "description": "Ghi UTF-8 vào output.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "content": {"type": "string"},
                    "verify_cmd": {"type": "string", "description": "Lệnh kiểm tra ≤20s."},
                },
                "required": ["path", "content"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "edit_file",
            "description": "Tìm-thay văn bản.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Tệp cần sửa."},
                    "target": {"type": "string", "description": "Đoạn gốc."},
                    "replacement": {"type": "string", "description": "Đoạn mới."},
                    "edits": {
                        "type": "array",
                        "description": "Các cặp tìm-thay.",
                        "items": {
                            "type": "object",
                            "properties": {
                                "target": {"type": "string"},
                                "replacement": {"type": "string"},
                            },
                            "required": ["target", "replacement"],
                        },
                    },
                    "verify_cmd": {"type": "string", "description": "Lệnh kiểm tra ≤20s."},
                },
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "view_image",
            "description": "Xem ảnh, crop 1:1.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "max_dim": {"type": "integer", "default": 1280},
                    "crop": {
                        "type": "object",
                        "description": "Vùng x,y,w,h.",
                        "properties": {
                            "x": {"type": "integer"},
                            "y": {"type": "integer"},
                            "w": {"type": "integer"},
                            "h": {"type": "integer"},
                        },
                        "required": ["x", "y", "w", "h"],
                    },
                },
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "gui_desktop",
            "description": "Desktop: action đơn, actions nhiều bước dùng type; scroll chỉ x,y,dy, không dx.",
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": ["screenshot", "click", "double_click", "triple_click", "move", "drag", "type", "key", "scroll", "scroll_stitch", "wait"],
                    },
                    "actions": {
                        "type": "array",
                        "description": "Danh sách bước.",
                        "items": {"type": "object"},
                    },
                    "x": {"type": "integer"},
                    "y": {"type": "integer"},
                    "to_x": {"type": "integer", "description": "X đích drag."},
                    "to_y": {"type": "integer", "description": "Y đích drag."},
                    "end_x": {"type": "integer"},
                    "end_y": {"type": "integer"},
                    "button": {"type": "string", "default": "left"},
                    "text": {"type": "string"},
                    "key": {"type": "string"},
                    "keys": {"type": "array", "items": {"type": "string"}},
                    "dy": {"type": "integer", "default": 0},
                    "max_scrolls": {"type": "integer", "default": 3, "description": "Cuộn tối đa 1..4."},
                    "seconds": {"type": "number", "default": 0.5},
                    "take_screenshot": {"type": "boolean", "default": True},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "x11_gui",
            "description": "X11 `DISPLAY=:99`; actions dùng action; cấm dừng Xvfb/xóa lock.",
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": ["screenshot", "click", "double_click", "triple_click", "move", "type", "key", "scroll", "scroll_stitch", "wait"],
                    },
                    "actions": {
                        "type": "array",
                        "description": "Danh sách bước.",
                        "items": {"type": "object"},
                    },
                    "x": {"type": "integer"},
                    "y": {"type": "integer"},
                    "text": {"type": "string"},
                    "key": {"type": "string"},
                    "scroll_dir": {"type": "string", "enum": ["up", "down"], "default": "down"},
                    "scroll_clicks": {"type": "integer", "default": 3},
                    "max_scrolls": {"type": "integer", "default": 3, "description": "Cuộn tối đa 1..4."},
                    "seconds": {"type": "number", "default": 0.5},
                    "take_screenshot": {"type": "boolean", "default": True},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "pin_fact",
            "description": "Ghim quy tắc qua nén.",
            "parameters": {
                "type": "object",
                "properties": {
                    "fact": {"type": "string", "description": "Nội dung ghim."},
                    "key": {"type": "string", "description": "Khóa ghi đè/xóa."},
                    "delete": {"type": "boolean", "description": "Xóa khóa."},
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "run_parallel",
            "description": "Chạy 2–4 lệnh bash song song.",
            "parameters": {
                "type": "object",
                "properties": {
                    "commands": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "2–4 lệnh bash.",
                    },
                    "timeout_sec": {"type": "integer", "default": 45},
                },
                "required": ["commands"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "start_job",
            "description": "Chạy một lệnh nền.",
            "parameters": {
                "type": "object",
                "properties": {
                    "command": {"type": "string", "description": "Lệnh nền."},
                    "label": {"type": "string", "description": "Nhãn."},
                    "mem_mb_est": {"type": "integer", "default": 256, "description": "RAM MB."},
                },
                "required": ["command"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "check_jobs",
            "description": "Trạng thái job.",
            "parameters": {
                "type": "object",
                "properties": {},
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "kill_job",
            "description": "Dừng job.",
            "parameters": {
                "type": "object",
                "properties": {
                    "job_id": {"type": "string", "description": "Mã job."},
                },
                "required": ["job_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "finish",
            "description": "Kết thúc sau kiểm tra.",
            "parameters": {
                "type": "object",
                "properties": {
                    "summary": {"type": "string"},
                },
                "required": ["summary"],
            },
        },
    },
]

TOOL_SCHEMAS: list[dict] = _BASE_TOOL_SCHEMAS

def build_system_prompt(
    *,
    has_gui_api: bool = True,
    has_x11: bool = True,
    has_parallel: bool = True,
    has_web_api: bool = True,
    has_docs_or_images: bool = True,
) -> str:
    """Build the fixed (per-episode immutable) core prompt.

    Surface-specific kit contracts and playbooks live in `helper/skills.py` (`skill_web_api`,
    `skill_files_vn`, `skill_ocr`, `skill_gui`) and are injected once into the first user turn,
    so this prefix never changes mid-episode and stays prompt-cache friendly.
    """
    parts = [
        "Kỹ sư AI tự chủ VNPT Track 2 (Linux, `/app`, xuất `/app/output/`). Quy trình riêng từng bề mặt (web/API, tệp VN, OCR, GUI) nằm ở mục `Kỹ năng` của lượt người dùng đầu/ghi chú ghim sau đó.",
        "1. **Dữ liệu gốc:** chỉ đọc `/app/files`, `/app/du_lieu_cu`, `/app/backup`; chỉ ghi `/app/output/`.",
        "2. **Kế hoạch (`pin_fact(key='plan', ...)`):** ghim kế hoạch toàn bài ngắn gồm nguồn + quy tắc ngoại lệ, kênh ghi/queue `N` mục, sanity-check số học trước khi commit và read-back xác minh. Đọc quy chế xong ghim `key='policy'` 1 lần, không đọc lại. Email/phụ lục đính chính (`<=ngày chốt`) đè quy chế gốc; tính lại số bằng Python; đọc phủ định; sửa đúng phạm vi.\n"
        "   - **Nhịp 3 pha:** (1) gom đọc/OCR song song → (2) tính bằng 1 script `exec_python` (`save_plan('plan', rows)` đóng băng baseline→target 1 lần, nhiều mục thêm `checklist` mặc định `\"pending\"`; loại trừ viết thành `skip` trong plan, so trạng thái bằng `assert_enum`) → (3) ghi bằng `apply_plan` (không tính lại % trên giá trị live) + read-back sớm; tới ~35–40% quỹ thời gian phải dừng đọc/phân trang để chạy batch write + read-back. Gom nhiều tool call độc lập trong 1 lượt.",
        "3. **Code-as-Action:** chạy thẳng `exec_python` (tránh `write_file` rồi copy lại, tránh `python3 -c`, không `cat /tmp/work/outputs/cmd_*.txt`). Đọc 1 tệp >=3 lần thì chuyển sang `exec_python`.",
        "4. **Hàm Python `/tmp/vnpt_kit.py`** (CHỈ gọi trong `exec_python`, KHÔNG phải tool trực tiếp; đã ưu tiên cài sẵn `requests`/`openpyxl`/`PIL`/`bs4`/`lxml`/`pypdf`/`pdfplumber`/`python-docx`/`chardet`/`pyyaml`/`pandas` khi setup thành công (fallback stdlib nếu thiếu); `/tmp` đã ở `sys.path`; chi tiết nhóm hàm theo bề mặt ở `Kỹ năng`):\n"
        "   - Trạng thái: `save_state(key, obj)->str`, `load_state(key, default=None)->Any` (`plan`/`checklist` → `/tmp/work/<key>.json`), `save_plan(name, rows)->str` (`rows`: `list[dict(id, baseline, target)|dict(id, skip)]`), `plan_summary(work_dir='/tmp/work')->list[dict]` (đọc trạng thái kế hoạch), `apply_plan(name, write_fn, read_fn)->dict` (khóa `written/skipped/refused/failed/read_failed`; bỏ qua nếu live==target, từ chối nếu live!=baseline, `read_failed` nếu `live is None` mà có baseline), `enum_of(rows, field)->list[str]`, `assert_enum(rows, field, literal)->literal` (ValueError nếu không thuộc giá trị quan sát), `load_session(path='/app/.session')->HttpSession`.",
        "5. **`/tmp/work/`:** tra `read_file(path, query=...)` thay vì lặp việc: `history.jsonl` | `outputs/cmd_*.txt` | `ocr/*.txt` | `jobs/j*.out` | `writes.jsonl`.",
    ]
    ops: list[str] = []
    if has_parallel:
        ops.append("- Song song/nền: `run_parallel`, `start_job`/`check_jobs`/`kill_job`.")
    if has_gui_api:
        ops.append("- `gui_desktop` (`http://gui.local:8000`): đơn lẻ dùng `\"action\"`, trong `actions` dùng `\"type\"`; `scroll` chỉ `x,y,dy` (`[-10,10]`, `!=0`, không `dx`), `key` dùng `\"keys\"` (mảng; cấm `Ctrl+Plus`/`-`), `wait` dùng `\"seconds\"`.")
    if has_x11:
        ops.append("- `x11_gui`: `actions=[{\"action\":...}]`; cấm `pkill Xvfb`/xóa `/tmp/.X99-lock`.")
    if ops:
        parts.append("6. **Thao tác:**\n   " + "\n   ".join(ops))
    parts.append("7. **Read-back trước `finish`:** kiểm trạng thái thật (API/UI), công thức `.xlsx` (không `None`), NFC, đủ mục. Luôn gọi tool mỗi lượt.")
    parts.append("8. **Chống bịa:** không tự điền suy đoán cho mục chưa xác minh/chưa ghi thật; ghi rõ trạng thái thiếu kèm lý do.")
    return "\n".join(parts)


SYSTEM_PROMPT = build_system_prompt(has_gui_api=True, has_x11=True, has_parallel=True)
