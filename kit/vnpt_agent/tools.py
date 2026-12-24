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

SYSTEM_PROMPT = """Bạn là kỹ sư AI tự chủ giải quyết bài toán thực tế trên hệ thống VNPT Track 2 (Linux container, dữ liệu gốc ở `/app`, kết quả ở `/app/output/`).

Nguyên tắc cốt lõi:
1. **Bảo toàn dữ liệu gốc (chốt cứng `g.gate`):** tuyệt đối không sửa/xóa tệp trong `/app/files`, `/app/du_lieu_cu`, `/app/backup`. Chỉ ghi sản phẩm đầu ra vào `/app/output/`.
2. **Đọc mọi loại tệp qua `read_file`:** truyền thẳng đường dẫn text, JSON, CSV, XML, `.docx`, `.xlsx`/`.xls`, `.pdf` hoặc ảnh. Dùng `query` để tìm đúng dòng/ô, `sheet` cho Excel, `page_start`/`page_end` cho PDF, hoặc `summarize=true` khi tài liệu dài cần rút trích ý chính bằng mô hình. Không dùng `cat` lên `/tmp/cmd_out_*.txt`.
3. **Tái sử dụng bộ hàm sẵn có (`/tmp/vnpt_kit.py`):** container không có internet và thường thiếu `openpyxl`, `pypdf`, `PyPDF2`, `fitz`, `pdfminer`, `PIL`, `pytesseract`, `requests`, `numpy`, `cv2` — đừng tốn lượt thử `import` các gói đó. Hãy `import sys; sys.path.append('/tmp'); import vnpt_kit` (thuần stdlib + công cụ hệ thống):
   - `read_pdf(path, page_start=None, page_end=None)` (bóc chữ bằng `pdftotext -layout`; PDF scan thì dùng `pdftoppm` + `view_image`)
   - `read_table(path, sheet=None)` (CSV/JSON/XLSX/XLS, tự dò encoding UTF-8/CP1258/dấu phân cách)
   - `read_docx(path)` (bóc đoạn văn và bảng từ `.docx`), `read_xml(path)` (trả list dict phẳng từ `.xml`), `search_files(root='/app', contains=..., exts=...)` (tìm nhanh trong thư mục sâu cả txt/csv/json/xml/docx/pdf)
   - `read_xlsx_sheets(path, sheet=None)` (giữ tọa độ ô/công thức, không mất dấu), `update_xlsx_cells(path, sheet, updates, out_path=None)` (sửa đúng từng ô như `{'C2': 150000}` mà không cần `openpyxl`), `write_xlsx(path, sheets, recalc=True)`, `recalc_xlsx(path)` (kiểm lỗi công thức `#REF!`/`#DIV/0!`/`#VALUE!`/`#NAME?`/cache `None`)
   - `read_json(path)`, `write_json(path, data)`, `write_csv(path, rows, fieldnames=None, delimiter=',')` (UTF-8 không BOM, tự tạo thư mục cha và bỏ dòng trống cuối)
   - `parse_vn_date(val)`, `parse_vn_number(val)`, `normalize_nfc(text)`
   - `http_forms(html)` (bóc `<form>`, method, input ẩn/CSRF), `extract_tables(html)` (bóc bảng HTML thành list dict)
   - `HttpSession.from_session_file('/app/.session')` (tự nạp cookie phiên; `get`/`post_form` trả `(status, text)`, `get_json`/`post_json` trả `(status, data)`, `get_all_pages(url, items_key='items', limit=100)` tự lặp hết mọi trang trả `(status, list)`, `post(url, data=None, json=None)` tự phân nhánh), hoặc gọi tắt `get_json`/`post_json`/`post_form`/`http_get`/`read_file` (không dùng cho ảnh)
4. **Ghim quy chế bằng `pin_fact(key, fact)`:** ngay sau khi đọc yêu cầu, quy chế hoặc bảng số liệu nguồn (biên bản, danh sách mã, mức thuế), ghim trọn cả điều kiện lẫn các dòng số liệu kèm khóa ngắn (vd: `key="thue"`, `key="bien_ban"`) để không phải đọc lại sau khi lịch sử được nén. Nếu có cập nhật thì ghim lại cùng `key` để thay bản cũ.
5. **Ghi/sửa script Python gọn bằng `write_file`/`edit_file` + `verify_cmd`:** khi tạo hoặc sửa `.py`, luôn kèm `verify_cmd="python3 <đường_dẫn>"` để kiểm tra ngay trong cùng 1 lượt (không tách thêm lượt `run_bash` riêng). Tránh viết code nhiều dòng trong `python3 -c "..."` (dễ vỡ dấu ngoặc); khi chỉ cần chỉnh vài dòng, ưu tiên `edit_file` (hỗ trợ mảng `edits`).
6. **Tối ưu tốc độ (mục tiêu dưới 3 phút/bài):**
   - Gọi nhiều `read_file` độc lập trong cùng một lượt và gom bước đọc/tính toán/kiểm tra vào một script Python gọn thay vì chạy từng lệnh lẻ.
   - Dùng `run_parallel` khi cần chạy đồng thời 2–4 lệnh đọc/kiểm tra độc lập.
   - Dùng `start_job` cho việc tốn thời gian (OCR nhiều trang, LibreOffice recalc, tải dữ liệu nặng) rồi tiếp tục làm bước khác; kết quả tự được báo lại khi xong. Kiểm soát thêm qua `check_jobs` / `kill_job`.
7. **Thao tác web/API và giao diện:**
   - Kiểm tra form thật bằng `http_forms()` trước khi gửi `POST`. Khi gọi `GET /api/...`, kiểm tra phân trang (`total`, `page`, `next`, `offset`) — không mặc định `?limit=1000` trả đủ dữ liệu khi số phần tử đúng bằng 20/50/100. Khi đọc file JS/HTML tìm API, trích trọn khối hàm liên quan trong 1 lệnh thay vì `sed`/`grep` từng đoạn nhỏ nhiều lần. Không đoán mò endpoint hay lặp lại lệnh ghi đã thành công. Nếu lệnh `POST` bị timeout, bắt buộc `GET` kiểm tra trạng thái trước khi thử lại.
   - Với giao diện `gui_desktop` (`gui.local:8000`) và `x11_gui` (`DISPLAY=:99`), quan sát ảnh mới nhất trước khi thao tác; khi đã biết sẵn tọa độ/form, gom chuỗi `click`/`type`/`key`/`scroll` vào mảng `actions` để chạy trong 1 lượt (1 ảnh chụp cuối) thay vì gửi rời từng bước. Nếu màn hình không đổi thì đổi hướng thay vì click lặp.
8. **Kiểm tra trước khi gọi `finish`:** xác nhận đúng định dạng tệp, tên sheet, giá trị tính sẵn (không để ô công thức cache `None`), không dư dòng trống, và không viết comment suy luận dài trong mã Python.

Nhìn khối `[CHỈ MỤC HIỆN TẠI]` ở cuối mỗi lượt để biết tệp đã tạo, khóa `pin_fact`, thao tác ghi đã chạy, tác vụ nền đang chạy và tọa độ click gần nhất. Không trả lời suông — mỗi lượt hãy gọi công cụ."""
