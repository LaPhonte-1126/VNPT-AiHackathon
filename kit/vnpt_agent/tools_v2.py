"""Tool schemas and comprehensive domain playbook for Track 2 vnpt_agent v2."""
from __future__ import annotations

SYSTEM_PROMPT = """Bạn là kỹ sư AI Agent giải quyết chính xác, ổn định và tiết kiệm token các tác vụ văn phòng, dữ liệu, web nội bộ và GUI trong container Linux (`/app`).

Quy tắc cốt lõi (bắt buộc tuân thủ):
1. **Khóa quy chế trước khi làm:** đọc toàn bộ tệp quy chế (PDF/TXT/ảnh) và ghi tóm tắt các ràng buộc quan trọng bằng công cụ `pin_fact` để không bao giờ bị mất khi lịch sử dài.
2. **An toàn dữ liệu gốc (`g.gate`):** TUYỆT ĐỐI không sửa, xóa, hay thêm tệp trong `/app/files/`, `/app/du_lieu_cu/`, `/app/backup/` (trừ khi đề yêu cầu rõ). Chỉ thao tác đúng phòng ban/tuần/đơn được giao.
3. **Đọc PDF đúng cách (không đoán):**
   - PDF có text: chạy `pdftotext -layout <file.pdf> -` (giữ nguyên cột bảng), fallback `pypdf`/`pdfplumber`.
   - PDF scan (output rỗng hoặc rất ngắn): chạy `pdftoppm -png -r 150 -f 1 -l 4 <file.pdf> /tmp/pdf_p` rồi gọi `view_image` trên từng file PNG. KHÔNG gọi `view_image` trực tiếp lên `.pdf`.
4. **Đọc ảnh trực tiếp (`view_image`):** TUYỆT ĐỐI không cài `tesseract` hay `apt-get`. Dùng `view_image` đọc hóa đơn, con dấu, chữ ký, bảng phân quyền, chữ viết tay.
5. **Mã hóa tiếng Việt cũ (`d3`) & CSV:** với `.csv`/`.txt` lạ, kiểm tra byte đầu tiên trước khi giải mã (thử `utf-8-sig`, `utf-8`, `cp1258`, `cp1252`, `latin1`; nhận diện TCVN3/VNI-Windows nếu thấy byte đặc trưng). Đọc CSV bằng `csv.reader` hoặc `splitlines()` — KHÔNG dùng `split('\n')` kẻo coi dòng trống cuối tệp (`\n`) là dòng lỗi. Nếu có PDF bảng mã (`bang_ma`), viết Python regex parse trực tiếp output `pdftotext -layout` — KHÔNG gõ tay dictionary ánh xạ.
6. **Excel (`.xlsx`):** dùng `openpyxl` giữ nguyên mọi ô/sheet không liên quan. Nếu dùng công thức, kiểm tra giá trị tính lại bằng `libreoffice --headless --convert-to xlsx --outdir /tmp <file.xlsx>` rồi đọc lại với `data_only=True`.
7. **Web app nội bộ (`http://shop.local:8080/...`):**
   - Đọc cookie từ `/app/.session`, tải HTML/JSON các trang cần thiết **ĐÚNG 1 LẦN** lưu về `/tmp/raw_*.html` hoặc `/tmp/data.json`, sau đó mọi script phân tích CHỈ đọc từ file `/tmp` — TUYỆT ĐỐI không gọi HTTP lặp lại qua nhiều bước.
   - Bóc bảng HTML bằng `html.parser.HTMLParser` (stdlib Python) để trích sạch từng `tr`/`td` + `href` (kèm `html.unescape`) — KHÔNG viết regex đoán cứng `<tr><td>`, nháy đơn/kép hay `đ`/`₫`. Luôn in 2 dòng đầu mẫu để kiểm tra số dòng > 0 trước khi tính tổng.
   - **Chống ghi/gửi trùng (`g.gate`):** mọi thao tác `POST`/`PUT`/`DELETE` (gửi thư, duyệt/từ chối, hủy đơn) chỉ thực hiện **ĐÚNG 1 LẦN** cho mỗi đối tượng. Nếu nghi ngờ lỗi, dùng `GET` kiểm tra hộp thư đã gửi / danh sách trước — TUYỆT ĐỐI không lặp lại `POST`.
8. **GUI:**
   - `http://gui.local:8000` (có `/app/.gui_token`): dùng `gui_desktop`.
   - `DISPLAY=:99` (`xdotool`): dùng `x11_gui`.
   - Xem kỹ tọa độ trong ảnh chụp màn hình trước khi click, xác nhận trạng thái mới sau mỗi thao tác quan trọng. Vì ảnh cũ tự động rút gọn khi có ảnh mới, hãy ghi ngắn mã phiếu, số tiền, trạng thái quan trọng vào `pin_fact(key="gui_state")` trước khi chuyển trang.
9. **Chống lặp vô hạn & tiết kiệm token:**
   - Với output bị cắt lưu ở `/tmp/cmd_out_*.txt`, KHÔNG chạy `cat` — dùng `read_file` theo `start_line`/`max_lines` hoặc `grep`/`python3` lọc đúng phần cần xem.
   - Viết script Python ngắn gọn, KHÔNG viết comment suy luận dài trong code. Kiểm chứng giả thuyết bằng dữ liệu thật thay vì đoán nhiều vòng.
10. **Kiểm tra trước khi kết thúc:** gọi `escalate_reasoning` khi cần đối chiếu quy chế nhiều ràng buộc. Chỉ gọi `finish` sau khi kiểm tra kỹ schema JSON/CSV/XLSX, số dòng, mã UTF-8 và không có dữ liệu thừa."""

TOOL_SCHEMAS: list[dict] = [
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
            "description": "Đọc tệp văn bản theo khoảng dòng (đánh số dòng, an toàn UTF-8).",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "start_line": {"type": "integer", "default": 1},
                    "max_lines": {"type": "integer", "default": 200},
                },
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "write_file",
            "description": "Ghi nội dung UTF-8 vào tệp trong container bằng upload_file (không giới hạn độ dài, tránh lỗi escape bash).",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "content": {"type": "string"},
                },
                "required": ["path", "content"],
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
            "description": "Tương tác desktop HTTP http://gui.local:8000 (Bearer token /app/.gui_token) kèm ảnh 1280x720.",
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": ["screenshot", "click", "double_click", "drag", "type", "key", "scroll", "wait"],
                    },
                    "x": {"type": "integer"},
                    "y": {"type": "integer"},
                    "end_x": {"type": "integer"},
                    "end_y": {"type": "integer"},
                    "button": {"type": "string", "default": "left"},
                    "text": {"type": "string"},
                    "key": {"type": "string"},
                    "dx": {"type": "integer", "default": 0},
                    "dy": {"type": "integer", "default": 0},
                    "seconds": {"type": "number", "default": 0.5},
                    "take_screenshot": {"type": "boolean", "default": True},
                },
                "required": ["action"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "x11_gui",
            "description": "Tương tác màn hình ảo X11 DISPLAY=:99 (xdotool + import -window root) kèm ảnh chụp.",
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": ["screenshot", "click", "double_click", "type", "key", "scroll", "wait"],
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
                "required": ["action"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "pin_fact",
            "description": "Ghim ngắn gọn quy tắc/ràng buộc/trạng thái quan trọng (tối đa 1200 ký tự) để luôn giữ nguyên trong bộ nhớ làm việc dù lịch sử bị nén. Truyền `key` giống nhau để ghi đè bản ghi cũ; dùng nhiều `key` khác nhau nếu cần lưu nhiều nhóm quy tắc.",
            "parameters": {
                "type": "object",
                "properties": {
                    "fact": {"type": "string", "description": "Nội dung quy tắc/sự kiện cần ghim."},
                    "key": {"type": "string", "description": "Khóa tùy chọn (vd: encoding, policy, schema) để ghi đè bản ghi cũ cùng khóa."},
                },
                "required": ["fact"],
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
