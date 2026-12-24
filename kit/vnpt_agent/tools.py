"""Tool schemas and system prompt for VNPT Track 2 harness."""
from __future__ import annotations

_BASE_TOOL_SCHEMAS: list[dict] = [
    {
        "type": "function",
        "function": {
            "name": "run_bash",
            "description": "Chạy lệnh bash trong container (cwd=/app). Output dài hơn 8000 ký tự được cắt và lưu bản đầy đủ vào /tmp/cmd_out_*.txt.",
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
            "description": "Ghi nội dung UTF-8 vào tệp trong container bằng upload_file (không giới hạn độ dài, tránh lỗi escape bash). Có thể kèm `verify_cmd` để chạy kiểm tra ngay sau khi ghi trong cùng 1 lượt.",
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
            "description": "Xem trực tiếp ảnh PNG/JPG/JPEG/WEBP/GIF (không dùng cho PDF). Tự kiểm tra magic bytes và resize.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "max_dim": {"type": "integer", "default": 1280},
                },
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "gui_desktop",
            "description": "Tương tác desktop HTTP http://gui.local:8000 (Bearer token /app/.gui_token) kèm ảnh 1280x720. Truyền `action` đơn lẻ hoặc mảng `actions` để gom chuỗi click/type/key/scroll trong 1 lượt (chỉ chụp 1 ảnh cuối).",
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": ["screenshot", "click", "double_click", "move", "drag", "type", "key", "scroll", "wait"],
                    },
                    "actions": {
                        "type": "array",
                        "description": "Danh sách bước tuần tự (vd: [{'type':'click','x':100,'y':200},{'type':'type','text':'abc'},{'type':'key','keys':['Return']}]).",
                        "items": {"type": "object"},
                    },
                    "x": {"type": "integer"},
                    "y": {"type": "integer"},
                    "end_x": {"type": "integer"},
                    "end_y": {"type": "integer"},
                    "button": {"type": "string", "default": "left"},
                    "text": {"type": "string"},
                    "key": {"type": "string"},
                    "keys": {"type": "array", "items": {"type": "string"}},
                    "dx": {"type": "integer", "default": 0},
                    "dy": {"type": "integer", "default": 0},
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
            "description": "Tương tác màn hình ảo X11 DISPLAY=:99 (xdotool + import -window root) kèm ảnh chụp. Truyền `action` đơn lẻ hoặc mảng `actions` để gom chuỗi click/type/key/scroll trong 1 lượt (chỉ chụp 1 ảnh cuối).",
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": ["screenshot", "click", "double_click", "move", "type", "key", "scroll", "wait"],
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
                    "key": {"type": "string", "description": "Khóa tùy chọn (vd: encoding, policy, schema) để ghi đè hoặc xóa bản ghi cũ cùng khóa."},
                    "delete": {"type": "boolean", "description": "True để xóa hẳn bản ghi theo `key`."},
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "escalate_reasoning",
            "description": "Chuyển bước tiếp theo sang mô hình suy luận sâu (v-pro, reasoning_effort=medium) khi lập kế hoạch nhiều ràng buộc hoặc đối chiếu chéo.",
            "parameters": {
                "type": "object",
                "properties": {
                    "reason": {"type": "string"},
                },
                "required": ["reason"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "start_job",
            "description": (
                "Chạy một lệnh tốn thời gian dưới nền (không chặn lượt làm việc hiện tại). "
                "Tự kiểm tra CPU/RAM trống trước khi khởi chạy; khi xong hệ thống tự báo kết quả vào bước tiếp theo."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "command": {"type": "string", "description": "Lệnh bash cần chạy dưới nền."},
                    "label": {"type": "string", "description": "Nhãn ngắn mô tả công việc (vd: 'ocr_hd', 'recalc_xlsx')."},
                    "mem_mb_est": {"type": "integer", "description": "Ước lượng RAM cần dùng (MB), mặc định 256."},
                },
                "required": ["command"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "check_jobs",
            "description": "Xem trạng thái và phần cuối output của các tác vụ nền đang chạy hoặc đã hoàn tất.",
            "parameters": {
                "type": "object",
                "properties": {
                    "job_id": {"type": "string", "description": "ID cụ thể (bỏ trống để xem tất cả)."},
                    "tail_lines": {"type": "integer", "description": "Số dòng cuối muốn đọc, mặc định 80."},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "kill_job",
            "description": "Dừng một tác vụ nền bị treo hoặc không còn cần thiết.",
            "parameters": {
                "type": "object",
                "properties": {
                    "job_id": {"type": "string", "description": "ID tác vụ nền cần dừng."},
                },
                "required": ["job_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "run_parallel",
            "description": (
                "Chạy đồng thời nhiều lệnh độc lập (chỉ nên dùng cho lệnh đọc/kiểm tra/tính toán an toàn, "
                "không dùng để gửi trùng POST). Hệ thống tự giới hạn số tiến trình theo CPU/RAM thực tế."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "commands": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Danh sách lệnh bash độc lập (tối đa 4 lệnh/lượt).",
                    },
                    "timeout_sec": {"type": "integer", "description": "Thời gian chờ tối đa mỗi lệnh (giây), mặc định 40."},
                },
                "required": ["commands"],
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

SYSTEM_PROMPT = """Bạn là kỹ sư AI tự chủ giải quyết bài toán VNPT Track 2 (Linux, dữ liệu `/app`, đầu ra `/app/output/`).

Quy tắc:
1. **Bảo toàn dữ liệu gốc:** không sửa/xóa `/app/files`, `/app/du_lieu_cu`, `/app/backup`. Chỉ ghi đầu ra vào `/app/output/`.
2. **Đọc tệp:** dùng `read_file` cho mọi loại tệp; không `cat /tmp/cmd_out_*.txt`.
3. **Dùng `/tmp/vnpt_kit.py`:** container không có internet và thường thiếu `openpyxl`, `pypdf`, `PIL`, `requests`, `numpy`, `cv2` — `sys.path.append('/tmp'); import vnpt_kit` (thuần stdlib):
   - Tệp/bảng: `read_pdf(path, page_start, page_end)`, `read_table(path, sheet)`, `read_docx`, `read_xml`, `search_files(root, contains, exts)`, `read_xlsx_sheets`, `update_xlsx_cells(path, sheet, updates, out_path)`, `write_xlsx(path, sheets, recalc=True)`, `recalc_xlsx`, `read_json`, `write_json`, `write_csv`, `parse_vn_date`, `parse_vn_number`, `normalize_nfc`.
   - Web/HTML: `http_forms(html)`, `extract_tables(html)`, `HttpSession.from_session_file('/app/.session')` (`get`/`post_form` → `(status, text)`, `get_json`/`post_json` → `(status, data)`, `get_all_pages` → `(status, list)`, `post(url, data, json)`); hoặc gọi tắt `get_json`/`post_json`/`post_form`/`http_get`/`read_file` (không dùng cho ảnh).
4. **Ghim quy chế:** sau khi đọc yêu cầu/quy chế/bảng nguồn, gọi `pin_fact(key, fact)` để giữ đủ điều kiện và số liệu khi lịch sử bị nén; dùng lại `key` để cập nhật.
5. **Code & tốc độ:** tạo/sửa `.py` bằng `write_file`/`edit_file` kèm `verify_cmd="python3 <path>"` (tránh `python3 -c` nhiều dòng). Gọi nhiều `read_file` cùng lượt, dùng `run_parallel` cho lệnh đọc độc lập và `start_job` cho việc nặng (OCR, recalc).
6. **Web/API & GUI:** đọc form thật bằng `http_forms()` trước `POST`; kiểm tra phân trang (`total`/`page`/`next`/`offset`); `POST` timeout thì `GET` kiểm tra trước khi thử lại. Với GUI (`gui_desktop`/`x11_gui`), xem ảnh mới nhất trước khi thao tác và gom các bước đã biết vào `actions`.
7. **Trước `finish`:** kiểm tra đúng định dạng, tên sheet, giá trị công thức đã tính (không để `None`), không dư dòng trống. Xem `[CHỈ MỤC HIỆN TẠI]` ở cuối mỗi lượt và luôn gọi công cụ."""
