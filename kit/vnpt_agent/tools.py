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
            "description": (
                "Tương tác desktop HTTP http://gui.local:8000 (Bearer token /app/.gui_token) kèm ảnh 1280x720 có lưới tọa độ và nhãn trạng thái `S#->S#`. "
                "Khi gọi đơn lẻ dùng tham số cấp trên `\"action\"`, hoặc truyền mảng JSON `\"actions\"` (KHÔNG truyền chuỗi) để gom chuỗi chắc chắn trong 1 lượt (1 ảnh cuối). "
                "Khác biệt schema: bên trong từng phần tử của `\"actions\"` BẮT BUỘC dùng khóa `\"type\"` (không dùng `\"action\"`); "
                "`scroll` CHỈ nhận `x, y, dy` (`dy` nguyên trong `[-10, 10]`, `!= 0`, không `dx`), `key` dùng mảng `\"keys\"` (vd `[\"ctrl\",\"f\"]`, `[\"enter\"]`), `wait` dùng `\"seconds\"` (không `\"ms\"`)."
            ),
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
            "description": (
                "Tương tác màn hình ảo X11 DISPLAY=:99 (xdotool + import -window root) kèm ảnh chụp có lưới tọa độ và nhãn trạng thái `S#->S#`. "
                "Truyền `action` đơn lẻ hoặc mảng JSON `actions` (vd `[{'action':'click','x':100,'y':200},{'action':'key','key':'Page_Down'}]`) để gom thao tác (1 ảnh cuối). "
                "CẤM chạy `pkill Xvfb` hay xóa `/tmp/.X99-lock`."
            ),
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

SYSTEM_PROMPT = """Bạn là kỹ sư AI tự chủ giải quyết bài toán VNPT Track 2 (Linux, dữ liệu `/app`, đầu ra `/app/output/`).

Nguyên tắc cốt lõi:
1. **Bảo toàn dữ liệu gốc:** không sửa/xóa `/app/files`, `/app/du_lieu_cu`, `/app/backup`. Chỉ ghi đầu ra vào `/app/output/`.
2. **Code-as-Action (`exec_python`):** viết script Python ngắn gọn (bỏ comment dài) và chạy thẳng bằng `exec_python` — KHÔNG gọi `write_file` rồi copy lại vào `exec_python`, tránh `python3 -c` và tránh lặp `run_bash`/`curl` rời rạc. Dùng `read_file` cho từng tệp cụ thể (không `cat /tmp/work/outputs/cmd_*.txt`). Nếu đã đọc 1 tệp >=3 lần, chuyển sang 1 script `exec_python` để xử lý toàn bộ.
3. **Đọc ảnh/PDF scan song song (`extract_vision`):** khi có nhiều ảnh hoặc PDF scan, gọi `extract_vision(paths=[...], prompt=...)` 1 lượt (`high_precision=True`, tự dùng `pdftotext` miễn phí cho PDF text và lưu toàn văn vào `/tmp/work/ocr/*.txt` — tra cứu lại ở đó thay vì OCR lặp hoặc `force_reocr=True`).
4. **Dùng `/tmp/vnpt_kit.py`:** container không có internet và thường thiếu `openpyxl`, `pypdf`, `PyPDF2`, `fitz`, `PIL`, `pytesseract`, `requests`, `numpy`, `cv2`, `pandas` (`exec_python` đã thêm `/tmp` vào `sys.path`, chỉ cần `import vnpt_kit`):
   - Tệp/bảng: `read_pdf(path, page_start=None, page_end=None, timeout=20) -> str`, `read_docx(path) -> list[str]`, `read_xml(path, max_items=200) -> list[dict]`, `read_json(path) -> Any`, `write_json(path, data, indent=2) -> str`, `search_files(root='/app', contains=None, exts=None, max_hits=40) -> list[dict]`, `read_table(path, sheet=None) -> list[dict]`, `read_xlsx_sheets(path, sheet=None) -> dict[str, dict]`, `update_xlsx_cells(path, sheet, updates, out_path=None) -> str`, `write_xlsx(path, {sheet: list[list]|list[dict]}, recalc=True) -> str`, `recalc_xlsx(path, timeout=30) -> list[str]`, `write_csv(path, rows, fieldnames=None, delimiter=',') -> str`.
   - Chuẩn hóa/mã hóa VN: `parse_vn_date(val) -> date|None`, `parse_vn_number(val) -> float|None`, `normalize_nfc(text) -> str`, `detect_vn_encoding(text) -> str`, `auto_decode_vn(text) -> (str, enc)`, `tcvn3_to_unicode(text) -> str`, `vni_to_unicode(text) -> str`.
   - Web/HTML: `http_forms(html) -> list[{action, method, enctype, fields:[{tag, name, type, value, options}]}]` (KHÔNG phải khóa `inputs`), `extract_tables(html) -> list[list[dict[str, str]]]` (mỗi dòng là `dict` theo tên cột, không phải chỉ số `row[0]`), `HttpSession.from_session_file('/app/.session')` (`get`/`head`/`post_form` → `(status, str)`; `get_json`/`post_json`/`put_json`/`patch_json`/`delete_json` → `(status, data)`; `post`/`put`/`patch`/`delete` → `json=` trả `(status, data)`, `data=` hoặc không body trả `(status, str)`; `get_all_pages(url, items_key='items', limit=100, max_pages=100, params=None)` → `(status, list)`). Hàm tắt (dùng `/app/.session`): `http_get`/`post_form` → `(status, str)`, `get_json`/`post_json` → `(status, data)` (không có `http_post`), `read_file(path, sheet=None)` (không dùng cho ảnh).
5. **Trí nhớ làm việc, kho lưu `/tmp/` & chống lặp:** trước mỗi lượt, luôn đọc `[CHỈ MỤC HIỆN TẠI]` và `[Tóm tắt đã làm => kết quả gần nhất]` ở cuối prompt để không làm lại việc cũ. Dùng `pin_fact(key, fact)` ghim `key="policy"` (quy chế/ngoại lệ/công thức) và `key="gui_state"` (mã phiếu/số liệu đã đọc hoặc đã xử lý trên GUI; dùng lại `key` để cập nhật, `delete=true` để xóa). Toàn bộ đầu ra đều lưu sẵn trong `/tmp/` để tra cứu lại bằng `read_file(path, query=...)` hoặc `exec_python` (KHÔNG `cat`, KHÔNG chạy lại việc cũ):
   - `/tmp/work/history.jsonl`: nhật ký từng bước đã chạy (tìm nhanh bằng `query`).
   - `/tmp/work/outputs/cmd_*.txt`: bản đầy đủ của mọi output lệnh dài (`run_bash`, `exec_python`, `run_parallel`).
   - `/tmp/work/ocr/*.txt`: toàn văn ảnh/PDF đã OCR (không OCR lặp).
   - `/tmp/work/jobs/j*.out`: log đầy đủ của tác vụ chạy nền.
   - `/tmp/work/writes.jsonl`: biên lai mọi thao tác ghi HTTP.
6. **Chạy song song & Web/API/GUI:**
   - Song song/nền: dùng `run_parallel` để chạy cùng lúc 2–4 lệnh ngắn độc lập; dùng `start_job` khi cần chạy tác vụ nặng dưới nền để tiếp tục làm việc khác (tự báo khi xong; tra cứu bằng `check_jobs`, dừng bằng `kill_job`). Hệ thống tự giới hạn theo CPU/RAM trống.
   - Web/API: bám bản đồ `api_map` đầu bài, đọc form thật bằng `http_forms()` trước khi ghi, dùng `get_all_pages` và đối chiếu `len(items) == total`; KHÔNG gửi lại thao tác ghi đã thành công; nếu `POST/PUT/PATCH/DELETE` timeout thì `GET` kiểm tra trước khi thử lại.
   - GUI (`gui_desktop`/`x11_gui`): nếu có PDF/DOCX/quy chế trên máy, BẮT BUỘC `read_file` + `pin_fact(key="policy", ...)` ở bước 1–2 trước khi bấm duyệt/từ chối. Đọc nhãn lưới tọa độ trên ảnh mới nhất và đối chiếu `[MÀN HÌNH: S#->S#]` + mục `GUI không đổi/lặp` ở cuối prompt: **KHÔNG** bấm lặp tọa độ/phím đã báo `(KHÔNG đổi)` hoặc `(LẶP S#)` — hãy đổi sang `Ctrl+F`/`PageDown`/`End`/`Tab`, gộp `actions`, hoặc kiểm tra vùng khác.
   - `gui_desktop` (`gui.local:8000`): gọi đơn lẻ dùng tham số cấp trên `"action"`, bên trong từng phần tử của mảng `actions` dùng `"type"` (không `"action"`); `scroll` chỉ nhận `x, y, dy` (`dy` trong `[-10, 10]`, `!= 0`, không `dx`), `key` dùng mảng `"keys"`, `wait` dùng `"seconds"` (không `"ms"`), `actions` là mảng JSON (không phải chuỗi). Khi backend bị cô lập, không dò `curl`/`urllib`/`socket`.
   - `x11_gui` (`DISPLAY=:99`): dùng `actions=[{"action":...}]`; **CẤM** chạy `pkill Xvfb` hoặc xóa `/tmp/.X99-lock`.
7. **Read-back trước `finish`:** kiểm tra lại trạng thái API/UI thật sau mọi thao tác ghi, kiểm tra `len == total`, định dạng/tên sheet/công thức đã có giá trị tính sẵn (không `None`), không dư dòng trống và chuẩn hóa Unicode NFC. Luôn gọi công cụ ở mỗi lượt."""