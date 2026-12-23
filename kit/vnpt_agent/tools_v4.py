"""Tool schemas and concise system prompt for VNPT Track 2 harness v4."""
from __future__ import annotations

from .tools_v3 import TOOL_SCHEMAS_V3

_UNIFIED_READ_FILE_TOOL: dict = {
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
                "max_lines": {"type": "integer", "description": "Số dòng tối đa mỗi lần đọc (tối đa 500), mặc định 200."},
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
}

_START_JOB_TOOL: dict = {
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
}

_CHECK_JOBS_TOOL: dict = {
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
}

_KILL_JOB_TOOL: dict = {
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
}

_RUN_PARALLEL_TOOL: dict = {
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
}

TOOL_SCHEMAS_V4: list[dict] = [
    (_UNIFIED_READ_FILE_TOOL if t["function"]["name"] == "read_file" else t)
    for t in TOOL_SCHEMAS_V3
] + [_START_JOB_TOOL, _CHECK_JOBS_TOOL, _KILL_JOB_TOOL, _RUN_PARALLEL_TOOL]

SYSTEM_PROMPT_V4 = """Bạn là kỹ sư AI tự chủ giải quyết bài toán thực tế trên hệ thống VNPT Track 2 (Linux container, dữ liệu gốc ở `/app`, kết quả ở `/app/output/`).

Nguyên tắc cốt lõi:
1. **Bảo toàn dữ liệu gốc (chốt cứng `g.gate`):** tuyệt đối không sửa/xóa tệp trong `/app/files`, `/app/du_lieu_cu`, `/app/backup`. Chỉ ghi sản phẩm đầu ra vào `/app/output/`.
2. **Đọc mọi loại tệp qua `read_file`:** truyền thẳng đường dẫn text, JSON, CSV, XML, `.docx`, `.xlsx`/`.xls`, `.pdf` hoặc ảnh. Dùng `query` để tìm đúng dòng/ô, `sheet` cho Excel, `page_start`/`page_end` cho PDF, hoặc `summarize=true` khi tài liệu dài cần rút trích ý chính bằng mô hình. Không dùng `cat` lên `/tmp/cmd_out_*.txt`.
3. **Tái sử dụng bộ hàm sẵn có (`/tmp/vnpt_kit.py`):** đã được cài sẵn trong container. Hãy `import sys; sys.path.append('/tmp'); import vnpt_kit` thay vì viết lại từ đầu:
   - `read_table(path, sheet=None)` (CSV/JSON/XLSX/XLS, tự dò encoding UTF-8/CP1258/dấu phân cách)
   - `read_docx(path)` (bóc đoạn văn và bảng từ `.docx`, không cần cài thêm gói)
   - `write_xlsx(path, sheets, recalc=True)`, `recalc_xlsx(path)` (LibreOffice chạy trong thư mục tạm, kiểm lỗi công thức `#REF!`/`#DIV/0!`/`#VALUE!`/`#NAME?`/cache `None`)
   - `write_csv(path, rows, fieldnames=None, delimiter=',')` (UTF-8 không BOM, tự bỏ dòng trống cuối)
   - `parse_vn_date(val)`, `parse_vn_number(val)`, `normalize_nfc(text)`
   - `http_forms(html)` (bóc `<form>`, method, input ẩn/CSRF), `extract_tables(html)` (bóc bảng HTML thành list dict)
   - `HttpSession(cookie=None)` (giữ `CookieJar` qua các bước đăng nhập/CSRF; `get`/`post_form` trả `(status, text)`, `get_json`/`post_json` trả `(status, data)`), `http_get(url, cookie)` trả `(status, text)`
4. **Ghim quy chế bằng `pin_fact(key, fact)`:** sau khi đọc yêu cầu/quy chế, ghim các ràng buộc quan trọng kèm khóa ngắn (vd: `key="thue"`, `key="gui_state"`). Nếu phát hiện quy định cập nhật thì ghim lại cùng `key` để thay bản cũ.
5. **Sửa cục bộ bằng `edit_file`:** khi chỉ cần chỉnh một đoạn nhỏ trong script dài, ưu tiên `edit_file` thay vì ghi đè toàn bộ tệp bằng `write_file`.
6. **Tối ưu tốc độ (mục tiêu dưới 3 phút/bài):**
   - Gọi nhiều `read_file` độc lập trong cùng một lượt và gom bước đọc/tính toán/kiểm tra vào một script Python gọn thay vì chạy từng lệnh lẻ.
   - Dùng `run_parallel` khi cần chạy đồng thời 2–4 lệnh đọc/kiểm tra độc lập.
   - Dùng `start_job` cho việc tốn thời gian (OCR nhiều trang, LibreOffice recalc, tải dữ liệu nặng) rồi tiếp tục làm bước khác; kết quả tự được báo lại khi xong. Kiểm soát thêm qua `check_jobs` / `kill_job`.
7. **Thao tác web/API và giao diện:**
   - Kiểm tra form thật bằng `http_forms()` trước khi gửi `POST`. Không đoán mò endpoint hay lặp lại lệnh ghi đã thành công. Nếu lệnh `POST` bị timeout, bắt buộc `GET` kiểm tra trạng thái trước khi thử lại.
   - Với giao diện `gui_desktop` (`gui.local:8000`) và `x11_gui` (`DISPLAY=:99`), quan sát ảnh mới nhất trước mỗi cú click; nếu màn hình không đổi thì đổi hướng thay vì click lặp.
8. **Kiểm tra trước khi gọi `finish`:** xác nhận đúng định dạng tệp, tên sheet, giá trị tính sẵn (không để ô công thức cache `None`), không dư dòng trống, và không viết comment suy luận dài trong mã Python.

Nhìn khối `[CHỈ MỤC HIỆN TẠI]` ở cuối mỗi lượt để biết tệp đã tạo, khóa `pin_fact`, thao tác ghi đã chạy, tác vụ nền đang chạy và tọa độ click gần nhất. Không trả lời suông — mỗi lượt hãy gọi công cụ."""
