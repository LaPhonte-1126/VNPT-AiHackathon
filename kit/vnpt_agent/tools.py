"""Tool schemas and system prompt for VNPT Track 2 harness."""
from __future__ import annotations

_BASE_TOOL_SCHEMAS: list[dict] = [
    {
        "type": "function",
        "function": {
            "name": "exec_python",
            "description": (
                "Chạy script Python trực tiếp trong container qua upload_file (không lỗi escape bash/WinError 206, "
                "tự kiểm tra cú pháp trên host trước khi chạy, tự thêm /tmp vào sys.path để import `vnpt_kit`). "
                "Container KHÔNG có `openpyxl`/`pypdf`/`PyPDF2`/`fitz`/`PIL`/`requests`/`pandas`/`numpy` — dùng `vnpt_kit.*`. "
                "Ưu tiên `exec_python` trực tiếp (KHÔNG gọi `write_file` rồi copy lại vào `exec_python`)."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "code": {"type": "string", "description": "Mã nguồn Python hoàn chỉnh cần thực thi."},
                    "save_as": {"type": "string", "default": "/tmp/solve.py", "description": "Đường dẫn lưu script trong container."},
                    "timeout_sec": {"type": "integer", "default": 45, "description": "Thời gian chờ tối đa (giây)."},
                },
                "required": ["code"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "extract_vision",
            "description": (
                "Trích xuất nguyên văn văn bản tiếng Việt, số liệu, ngày tháng và bảng Markdown "
                "từ NHIỀU ảnh hoặc trang PDF scan SONG SONG trong 1 lượt (nhanh hơn nhiều so với gọi `view_image` từng tệp; "
                "trả về văn bản bền vững không bị rơi khỏi ngữ cảnh khi nén lịch sử)."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "paths": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Danh sách đường dẫn ảnh (.png/.jpg/.jpeg/.webp/.gif) hoặc PDF trong container.",
                    },
                    "prompt": {"type": "string", "description": "Mô tả các trường, con số hoặc bảng cần trích xuất chính xác."},
                    "page_start": {"type": "integer", "default": 1, "description": "Trang PDF bắt đầu."},
                    "page_end": {"type": "integer", "default": 8, "description": "Trang PDF kết thúc."},
                    "high_precision": {"type": "boolean", "default": False, "description": "Mặc định False (chạy v-swift trước cho nhanh, harness tự nâng riêng từng ảnh lên v-pro nếu phát hiện [mờ]/bảng lỗi/rỗng). Chỉ đặt True ngay từ đầu khi ảnh có con dấu, chữ ký hoặc chữ viết tay khó."},
                    "force_reocr": {"type": "boolean", "default": False, "description": "True CHỈ khi bản OCR trước báo [mờ] hoặc thiếu chữ (tối đa 1 lần/ảnh; harness tự chặn nếu bản v-pro đã đầy đủ)."},
                },
                "required": ["paths"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "run_bash",
            "description": "Chạy lệnh bash trong container (cwd=/app). Output dài hơn 8000 ký tự được rút gọn trên prompt và lưu toàn bộ bản đầy đủ vào /tmp/work/outputs/cmd_*.txt.",
            "parameters": {
                "type": "object",
                "properties": {
                    "command": {"type": "string", "description": "Lệnh bash cần thực thi."},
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
            "description": (
                "Đọc thông minh mọi loại tệp: văn bản/code/JSON/CSV/XML, Word (.docx), Excel (.xlsx/.xls), PDF (.pdf) và ảnh (.png/.jpg/.webp/.gif/.bmp). "
                "Hỗ trợ `query` (tìm đúng đoạn cần xem), `sheet` (chọn sheet Excel), `page_start`/`page_end` (trang PDF), "
                "và `summarize=true` (dùng mô hình rút trích ý chính từ tài liệu dài thay vì cắt theo từ khóa)."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Đường dẫn tệp trong container."},
                    "start_line": {"type": "integer", "description": "Dòng bắt đầu (text/CSV/Excel), mặc định 1."},
                    "max_lines": {"type": "integer", "description": "Số dòng tối đa mỗi lần đọc (tối đa 800), mặc định 400."},
                    "sheet": {"type": "string", "description": "Tên sheet (dành cho Excel)."},
                    "page_start": {"type": "integer", "description": "Trang PDF bắt đầu, mặc định 1."},
                    "page_end": {"type": "integer", "description": "Trang PDF kết thúc, mặc định 5."},
                    "query": {"type": "string", "description": "Từ khóa/mã cần tìm chính xác trong tệp kèm ngữ cảnh."},
                    "summarize": {
                        "type": "boolean",
                        "description": "True để rút trích ý/quy định quan trọng bằng LLM thay vì đổ toàn bộ văn bản dài.",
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
            "description": "Ghi nội dung UTF-8 vào tệp dữ liệu/đầu ra (`/app/output/*`). KHÔNG dùng `write_file` cho script Python cần chạy ngay rồi copy lại vào `exec_python` — hãy gọi thẳng `exec_python(code=...)` (hoặc kèm `verify_cmd` nếu bắt buộc dùng `write_file`).",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "content": {"type": "string"},
                    "verify_cmd": {"type": "string", "description": "Lệnh kiểm tra ngắn (tối đa 20s) chạy ngay sau khi ghi nếu không lỗi cú pháp."},
                },
                "required": ["path", "content"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "edit_file",
            "description": (
                "Sửa một hoặc nhiều đoạn ngắn trong tệp có sẵn bằng tìm-và-thay chính xác (mỗi đoạn khớp đúng 1 lần). "
                "Truyền `(target, replacement)` hoặc mảng `edits=[{'target':..., 'replacement':...}]` để sửa nhiều chỗ trong 1 lượt. "
                "Có thể kèm `verify_cmd` để kiểm tra ngay sau khi sửa."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Đường dẫn tệp cần sửa trong container."},
                    "target": {"type": "string", "description": "Đoạn văn bản gốc cần thay (khi sửa 1 chỗ)."},
                    "replacement": {"type": "string", "description": "Đoạn văn bản mới thay thế (khi sửa 1 chỗ)."},
                    "edits": {
                        "type": "array",
                        "description": "Danh sách cặp sửa tuần tự để áp dụng cùng lúc (atomically).",
                        "items": {
                            "type": "object",
                            "properties": {
                                "target": {"type": "string"},
                                "replacement": {"type": "string"},
                            },
                            "required": ["target", "replacement"],
                        },
                    },
                    "verify_cmd": {"type": "string", "description": "Lệnh kiểm tra ngắn (tối đa 20s) chạy ngay sau khi sửa nếu không lỗi cú pháp."},
                },
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "view_image",
            "description": "Xem trực tiếp 1 ảnh PNG/JPG/JPEG/WEBP/GIF (không dùng cho PDF). Tùy chọn `crop={x,y,w,h}` để cắt 1:1 độ phân giải gốc soi con dấu/chữ ký/số nhỏ (tiết kiệm token ảnh). Nhiều ảnh/PDF scan ưu tiên `extract_vision`.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "max_dim": {"type": "integer", "default": 1280},
                    "crop": {
                        "type": "object",
                        "description": "Tùy chọn cắt vùng 1:1 từ ảnh gốc PNG: {'x': int, 'y': int, 'w': int, 'h': int}.",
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
            "description": (
                "Tương tác desktop HTTP http://gui.local:8000 (Bearer token /app/.gui_token) kèm ảnh 1280x720 có lưới tọa độ và nhãn trạng thái `S#->S#`. "
                "Khi gọi đơn lẻ dùng tham số cấp trên `\"action\"`, hoặc truyền mảng JSON `\"actions\"` (KHÔNG truyền chuỗi) để gom >=2 thao tác thật trong 1 lượt (harness tự chụp ảnh cuối, KHÔNG cần kèm `wait`/`screenshot` cuối). "
                "Khác biệt schema: bên trong từng phần tử của `\"actions\"` BẮT BUỘC dùng khóa `\"type\"` (không dùng `\"action\"`); "
                "`scroll` CHỈ nhận `x, y, dy` (`dy` nguyên trong `[-10, 10]`, `!= 0`, không `dx`), `key` dùng mảng `\"keys\"` (vd `[\"ctrl\",\"f\"]`, `[\"enter\"]`), `wait` dùng `\"seconds\"` (không `\"ms\"`)."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": ["screenshot", "click", "double_click", "triple_click", "move", "drag", "type", "key", "scroll", "scroll_stitch", "wait"],
                    },
                    "actions": {
                        "type": "array",
                        "description": "Danh sách bước tuần tự (vd: [{'type':'click','x':100,'y':200},{'type':'type','text':'abc'},{'type':'key','keys':['Return']}]).",
                        "items": {"type": "object"},
                    },
                    "x": {"type": "integer"},
                    "y": {"type": "integer"},
                    "to_x": {"type": "integer", "description": "Tọa độ đích X cho `drag` (cũng tự nhận `end_x`)."},
                    "to_y": {"type": "integer", "description": "Tọa độ đích Y cho `drag` (cũng tự nhận `end_y`)."},
                    "end_x": {"type": "integer"},
                    "end_y": {"type": "integer"},
                    "button": {"type": "string", "default": "left"},
                    "text": {"type": "string"},
                    "key": {"type": "string"},
                    "keys": {"type": "array", "items": {"type": "string"}},
                    "dy": {"type": "integer", "default": 0},
                    "max_scrolls": {"type": "integer", "default": 3, "description": "Số lần cuộn tối đa cho `scroll_stitch` (1..4)."},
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
            "description": (
                "Tương tác màn hình ảo X11 DISPLAY=:99 (xdotool + import -window root) kèm ảnh chụp có lưới tọa độ và nhãn trạng thái `S#->S#`. "
                "Truyền `action` đơn lẻ hoặc mảng JSON `actions` (vd `[{'action':'click','x':100,'y':200},{'action':'key','key':'Page_Down'}]`) để gom >=2 thao tác thật (harness tự chụp ảnh cuối, KHÔNG cần kèm `wait`/`screenshot` cuối). "
                "CẤM chạy `pkill Xvfb` hay xóa `/tmp/.X99-lock`."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": ["screenshot", "click", "double_click", "triple_click", "move", "type", "key", "scroll", "scroll_stitch", "wait"],
                    },
                    "actions": {
                        "type": "array",
                        "description": "Danh sách bước tuần tự (vd: [{'action':'click','x':100,'y':200},{'action':'type','text':'abc'},{'action':'key','key':'Return'}]).",
                        "items": {"type": "object"},
                    },
                    "x": {"type": "integer"},
                    "y": {"type": "integer"},
                    "text": {"type": "string"},
                    "key": {"type": "string"},
                    "scroll_dir": {"type": "string", "enum": ["up", "down"], "default": "down"},
                    "scroll_clicks": {"type": "integer", "default": 3},
                    "max_scrolls": {"type": "integer", "default": 3, "description": "Số lần cuộn tối đa cho `scroll_stitch` (1..4)."},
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
            "description": "Ghim ngắn gọn quy tắc/ràng buộc/trạng thái quan trọng (tối đa 1200 ký tự) để luôn giữ nguyên trong bộ nhớ làm việc dù lịch sử bị nén. Truyền `key` giống nhau để ghi đè bản ghi cũ; đặt `delete=true` kèm `key` để xóa hẳn bản ghi.",
            "parameters": {
                "type": "object",
                "properties": {
                    "fact": {"type": "string", "description": "Nội dung quy tắc/sự kiện cần ghim."},
                    "key": {"type": "string", "description": "Khóa tùy chọn (vd: plan, policy, gui_state, encoding, schema) để ghi đè hoặc xóa bản ghi cũ cùng khóa."},
                    "delete": {"type": "boolean", "description": "True để xóa hẳn bản ghi theo `key`."},
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "run_parallel",
            "description": "Chạy SONG SONG tối đa 4 lệnh bash độc lập (tự giới hạn theo CPU/RAM trống của container). Output dài được lưu toàn bộ vào /tmp/work/outputs/cmd_*.txt.",
            "parameters": {
                "type": "object",
                "properties": {
                    "commands": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Danh sách 2–4 lệnh bash độc lập cần chạy song song.",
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
            "description": "Khởi chạy 1 lệnh nặng chạy nền (setsid, tự kiểm tra CPU/RAM trống của container). Log đầy đủ lưu tại /tmp/work/jobs/j*.out và tự động báo khi hoàn tất.",
            "parameters": {
                "type": "object",
                "properties": {
                    "command": {"type": "string", "description": "Lệnh bash/python cần chạy nền."},
                    "label": {"type": "string", "description": "Nhãn ngắn mô tả công việc."},
                    "mem_mb_est": {"type": "integer", "default": 256, "description": "RAM ước tính cần (MB)."},
                },
                "required": ["command"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "check_jobs",
            "description": "Kiểm tra trạng thái và 20 dòng log mới nhất của các tác vụ nền đang chạy hoặc vừa xong (kèm đường dẫn /tmp/work/jobs/j*.out).",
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
            "description": "Dừng hẳn 1 tác vụ nền đang chạy theo `job_id` (vd: `j1`), kèm toàn bộ tiến trình con.",
            "parameters": {
                "type": "object",
                "properties": {
                    "job_id": {"type": "string", "description": "Mã tác vụ nền cần dừng (vd: j1)."},
                },
                "required": ["job_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "finish",
            "description": "Kết thúc tác vụ. Harness tự kiểm tra SHA-256 dữ liệu gốc, cấu trúc JSON/CSV/XLSX trong /app/output trước khi cho phép kết thúc.",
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
) -> str:
    """Build a lean, surface-aware system prompt to avoid sending unused rules every step."""
    parts = [
        """Bạn là kỹ sư AI tự chủ giải quyết bài toán VNPT Track 2 (Linux, dữ liệu `/app`, đầu ra `/app/output/`).

Nguyên tắc cốt lõi:
1. **Bảo toàn dữ liệu gốc:** không sửa/xóa `/app/files`, `/app/du_lieu_cu`, `/app/backup`. Chỉ ghi đầu ra vào `/app/output/`.
2. **Lập kế hoạch chuỗi thao tác từ đầu (`pin_fact(key='plan', ...)`):** sau khi gom đủ tài liệu/ảnh/bảng đầu, gọi `pin_fact(key='plan', fact=...)` 1 lần để chuẩn bị sẵn **hàng đợi & chuỗi đi ít bước nhất** (không viết lại đề bài chung chung):
   - `Mục tiêu:` tệp đầu ra, định dạng, điều kiện xong.
   - `Nguồn (1 lượt):` gom đủ file/PDF/ảnh/API song song; đọc xong ghim `key='policy'` đúng 1 lần, KHÔNG quay lại đọc/zoom/ghim lại.
   - `Hàng đợi & Chuỗi lặp:` CLI/API gom hết `N` mục vào `1` script `exec_python`; GUI liệt kê đủ mã/dòng cần xử lý `[m1, m2, ...]`, dò đúng `1` mục đầu chốt chuỗi mẫu (URL/phím tắt/nút/ô nhập/Lưu), rồi lặp `N-1` mục bằng `actions=[...]` (>=2 thao tác thật mỗi lượt, bỏ `wait`/`screenshot` cuối).
   - `Chốt:` read-back trạng thái thật (DB/API/UI/công thức) trước `finish`, ghi tăng dần kết quả đã xác minh. Chỉ cập nhật `[x]`/`[ ]` theo mốc lớn.
   - `Nhịp 3 pha:` (1) gom đọc/OCR song song 1–2 lượt đầu → (2) tính & kiểm tra toàn bộ bằng 1 script Python (lưu `/tmp/work/plan.json`; bài nhiều mục có thể lưu `/tmp/work/checklist.json` mặc định `"pending"`) → (3) thực thi ghi batch + read-back xác nhận sớm trước khi sát trần thời gian.
3. **Code-as-Action (`exec_python`):** viết script Python ngắn gọn (không comment dài) chạy thẳng bằng `exec_python` — tránh `write_file` rồi copy lại, tránh `python3 -c` và tránh lặp `run_bash`/`curl` rời rạc. Dùng `read_file` cho từng tệp (không `cat /tmp/work/outputs/cmd_*.txt`). Nếu đã đọc 1 tệp >=3 lần, chuyển sang script `exec_python`.
4. **OCR song song (`extract_vision`):** khi có nhiều ảnh/PDF scan, gọi `extract_vision(paths=[...])` 1 lượt (mặc định `v-swift`, tự nâng từng ảnh mờ/lỗi lên `v-pro`, tự dùng `pdftotext` cho PDF text, lưu toàn văn vào `/tmp/work/ocr/*.txt` — không OCR lặp).
5. **Dùng `/tmp/vnpt_kit.py`:** container không có internet và thường thiếu `openpyxl`, `pypdf`, `PyPDF2`, `fitz`, `PIL`, `pytesseract`, `requests`, `numpy`, `cv2`, `pandas` (`exec_python` đã thêm `/tmp` vào `sys.path`):
   - Tệp/bảng: `read_pdf(path, page_start=None, page_end=None, timeout=20) -> str`, `read_docx(path) -> list[str]`, `read_xml(path, max_items=200) -> list[dict]`, `read_json(path) -> Any`, `write_json(path, data, indent=2) -> str`, `search_files(root='/app', contains=None, exts=None, max_hits=40) -> list[dict]`, `read_table(path, sheet=None) -> list[dict]`, `read_xlsx_sheets(path, sheet=None) -> dict[str, dict]`, `update_xlsx_cells(path, sheet, updates, out_path=None) -> str`, `write_xlsx(path, {sheet: list[list]|list[dict]}, recalc=True) -> str`, `recalc_xlsx(path, timeout=30) -> list[str]`, `write_csv(path, rows, fieldnames=None, delimiter=',') -> str`.
   - Chuẩn hóa/mã hóa VN: `parse_vn_date(val) -> date|None`, `parse_vn_number(val) -> float|None`, `normalize_nfc(text) -> str`, `detect_vn_encoding(text) -> str`, `auto_decode_vn(text) -> (str, enc)`, `tcvn3_to_unicode(text) -> str`, `vni_to_unicode(text) -> str`.
   - Web/HTML: `http_forms(html) -> list[{action, method, enctype, fields:[{tag, name, type, value, options}]}]` (không phải `inputs`), `extract_tables(html) -> list[list[dict[str, str]]]` (dòng là `dict` theo tên cột, không phải `row[0]`), `HttpSession.from_session_file('/app/.session')` (`get`/`head`/`post_form` → `(status, str)`; `get_json`/`post_json`/`put_json`/`patch_json`/`delete_json` → `(status, data)`; `post`/`put`/`patch`/`delete` → `json=` trả `(status, data)`, `data=`/rỗng trả `(status, str)`; `get_all_pages(url, items_key='items', limit=100, max_pages=100, params=None)` → `(status, list)`). Hàm tắt: `http_get`/`post_form` → `(status, str)`, `get_json`/`post_json` → `(status, data)` (không có `http_post`), `read_file(path, sheet=None)` (không dùng cho ảnh).
6. **Bộ nhớ `/tmp/work/` & chống lặp:** đọc `[CHỈ MỤC HIỆN TẠI]` và `[Tóm tắt đã làm => kết quả gần nhất]` ở cuối prompt để không lặp việc cũ. Đầu ra đầy đủ lưu sẵn trong `/tmp/work/` (tra bằng `read_file(path, query=...)`):
   - `/tmp/work/history.jsonl` (nhật ký từng bước) | `/tmp/work/outputs/cmd_*.txt` (output lệnh dài) | `/tmp/work/ocr/*.txt` (toàn văn OCR) | `/tmp/work/jobs/j*.out` (log chạy nền) | `/tmp/work/writes.jsonl` (biên lai ghi HTTP)."""
    ]
    ops: list[str] = []
    if has_parallel:
        ops.append("- Song song/nền: `run_parallel` (2–4 lệnh độc lập), `start_job`/`check_jobs`/`kill_job` (việc nặng chạy nền).")
    ops.append("- Web/API: bám `api_map`, `http_forms()`, `get_all_pages` (so `len(items) == total`); timeout khi ghi thì `GET` kiểm tra trước.")
    if has_gui_api or has_x11:
        ops.append("- GUI: lưới 100px + chữ thập đỏ; theo dõi `[MÀN HÌNH: S#->S#]` và `diff%`. Ghim `key='policy'`, `key='plan'`, `key='gui_state'`; không lặp thao tác báo `(KHÔNG đổi)`/`(LẶP S#)`.")
    if has_gui_api:
        ops.append("- `gui_desktop`: đơn lẻ dùng `\"action\"`, trong `actions` dùng `\"type\"`; `scroll` chỉ nhận `x,y,dy` (`[-10, 10]`, `!=0`), `key` dùng `\"keys\"` (cấm `Ctrl+Plus`/`-`), `wait` dùng `\"seconds\"`.")
    if has_x11:
        ops.append("- `x11_gui`: `actions=[{\"action\":...}]`; cấm `pkill Xvfb`/xóa `/tmp/.X99-lock`.")
    parts.append("7. **Thao tác:**\n   " + "\n   ".join(ops))
    parts.append("8. **Read-back trước `finish`:** đọc lại trạng thái thật (API/UI — kiểm đúng cột trạng thái/mã lý do đã lưu, KHÔNG báo theo dự định), kiểm tra định dạng/công thức `.xlsx` (không `None`), Unicode NFC, đủ mục theo đề bài. Luôn gọi công cụ mỗi lượt.")
    parts.append("9. **Chống suy đoán & không bịa kết quả:** không bao giờ tự điền giá trị suy đoán hoặc giả vờ hoàn tất cho trường/mục chưa xác minh hay chưa ghi thật khi dữ liệu thiếu hoặc sắp hết giờ; ghi rõ trạng thái thiếu/chưa xác minh kèm lý do cụ thể.")
    return "\n".join(parts)


SYSTEM_PROMPT = build_system_prompt(has_gui_api=True, has_x11=True, has_parallel=True)