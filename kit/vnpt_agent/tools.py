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
                    "high_precision": {"type": "boolean", "default": True, "description": "Mặc định True (dùng v-pro ngay từ lần 1 để đọc nét số/bảng). Chỉ đặt False khi muốn OCR nhanh ảnh chữ lớn đơn giản."},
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
            "description": "Xem trực tiếp 1 ảnh PNG/JPG/JPEG/WEBP/GIF (không dùng cho PDF). Nếu có nhiều ảnh hoặc PDF scan, ưu tiên `extract_vision` để chạy song song.",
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
            "description": "Tương tác desktop HTTP http://gui.local:8000 (Bearer token /app/.gui_token) kèm ảnh 1280x720 có lưới tọa độ. Truyền `action` đơn lẻ hoặc mảng `actions` để gom chuỗi click/type/key/scroll trong 1 lượt (chỉ chụp 1 ảnh cuối). `scroll` chỉ nhận `x, y, dy` (dy != 0).",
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
            "description": "Tương tác màn hình ảo X11 DISPLAY=:99 (xdotool + import -window root) kèm ảnh chụp có lưới tọa độ. Truyền `action` đơn lẻ hoặc mảng `actions` để gom chuỗi click/type/key/scroll trong 1 lượt (chỉ chụp 1 ảnh cuối).",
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

Nguyên tắc cốt lõi:
1. **Bảo toàn dữ liệu gốc:** không sửa/xóa `/app/files`, `/app/du_lieu_cu`, `/app/backup`. Chỉ ghi đầu ra vào `/app/output/`.
2. **Code-as-Action (`exec_python`):** viết script Python ngắn gọn (tránh comment dài) và chạy trực tiếp bằng `exec_python` — KHÔNG gọi `write_file` rồi copy lại vào `exec_python`, tránh `python3 -c` và tránh lặp `run_bash`/`curl` rời rạc. Dùng `read_file` cho từng tệp cụ thể (không `cat /tmp/cmd_out_*.txt`).
3. **Đọc ảnh/PDF scan song song (`extract_vision`):** khi có nhiều ảnh hoặc PDF scan, gọi `extract_vision(paths=[...], prompt=...)` 1 lượt (mặc định `high_precision=True`, tự dùng `pdftotext` miễn phí cho PDF text và lưu toàn văn OCR vào `/tmp/vnpt_ocr/*.txt` để tra cứu lại bằng `exec_python`/`read_file` thay vì gọi OCR lặp hay `force_reocr=True`).
4. **Dùng `/tmp/vnpt_kit.py`:** container không có internet và thường thiếu `openpyxl`, `pypdf`, `PIL`, `requests`, `numpy`, `cv2`, `pandas` (`exec_python` đã thêm `/tmp` vào `sys.path`, chỉ cần `import vnpt_kit`):
   - Tệp/bảng: `read_pdf(path, page_start, page_end)`, `read_table(path, sheet)`, `read_docx(path)`, `read_xml(path)`, `search_files(root, contains, exts)`, `read_xlsx_sheets(path, sheet)`, `update_xlsx_cells(path, sheet, updates, out_path)`, `write_xlsx(path, {sheet: list[list] | list[dict]}, recalc=True)`, `recalc_xlsx(path)`, `read_json(path)`, `write_json(path, data)`, `write_csv(path, rows)`, `parse_vn_date(val)`, `parse_vn_number(val)`, `normalize_nfc(text)`, `auto_decode_vn(text)` / `tcvn3_to_unicode` / `vni_to_unicode`.
   - Web/HTML: `http_forms(html)` → `[{action, method, enctype, fields:[{tag, name, type, value, options}]}]` (KHÔNG phải khóa `inputs`), `extract_tables(html)`, `HttpSession.from_session_file('/app/.session')` (`get`/`post_form`/`put`/`patch`/`delete` → `(status, text)`, `get_json`/`post_json` → `(status, data)`, `get_all_pages` → `(status, list)`, `post(url, data, json)`), cùng hàm tắt `http_get`/`get_json`/`post_json`/`post_form`/`read_file` (không dùng cho ảnh).
5. **Ghim quy chế:** sau khi đọc yêu cầu/quy chế/bảng nguồn, gọi `pin_fact(key, fact)` để giữ đủ ngoại lệ và công thức; dùng lại `key` để cập nhật.
6. **Web/API & GUI:** đọc form thật bằng `http_forms()` trước khi ghi; dùng `get_all_pages` và kiểm tra `len(items) == total`; nếu `POST/PUT/PATCH/DELETE` timeout thì `GET` kiểm tra trước khi thử lại. Với GUI (`gui_desktop`/`x11_gui`), nếu có tài liệu quy chế/PDF trên máy thì BẮT BUỘC `read_file` + `pin_fact(key="policy", ...)` ở bước 1–2 trước khi thao tác; đọc nhãn lưới tọa độ trên mép ảnh chụp mới nhất để click đúng `(x, y)` và gom các bước chắc chắn vào mảng `actions` (`gui_desktop` dùng `"type"`, `scroll` chỉ nhận `x, y, dy` với `dy != 0`, `key` dùng `"keys"`).
7. **Read-back trước `finish`:** kiểm tra lại trạng thái API thật sau mọi thao tác ghi, kiểm tra `len == total`, định dạng/tên sheet/công thức đã có giá trị tính sẵn (không `None`), không dư dòng trống và chuẩn hóa Unicode NFC. Xem `[CHỈ MỤC HIỆN TẠI]` ở cuối mỗi lượt và luôn gọi công cụ."""