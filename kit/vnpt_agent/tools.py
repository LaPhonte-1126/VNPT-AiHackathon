"""Tool schemas and system prompt for VNPT Track 2 harness."""
from __future__ import annotations

_BASE_TOOL_SCHEMAS: list[dict] = [
    {
        "type": "function",
        "function": {
            "name": "exec_python",
            "description": (
                "Chạy Python trong container (`/tmp` đã ở `sys.path` cho `vnpt_kit`, tự kiểm cú pháp trước khi chạy). "
                "Thiếu `openpyxl`/`pypdf`/`PIL`/`requests`/`pandas`/`numpy` — dùng `vnpt_kit.*`. Chạy thẳng `code`, không qua `write_file`."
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
                "Trích xuất chữ Việt, số, ngày và bảng Markdown từ nhiều ảnh/PDF scan SONG SONG trong 1 lượt "
                "(lưu văn bản bền vững vào `/tmp/work/ocr/*.txt`; tra cứu nguồn bằng `/tmp/work/ocr/index.json` hoặc `vnpt_kit.ocr_index()`)."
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
                    "high_precision": {"type": "boolean", "default": False, "description": "True chỉ khi có dấu/chữ ký/chữ viết tay khó (mặc định False: v-swift trước, tự nâng v-pro nếu mờ)."},
                    "force_reocr": {"type": "boolean", "default": False, "description": "True chỉ khi bản trước báo [mờ]/thiếu chữ (tối đa 1 lần/ảnh)."},
                },
                "required": ["paths"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "run_bash",
            "description": "Chạy bash trong container (cwd=/app). Output >8000 ký tự lưu tại `/tmp/work/outputs/cmd_*.txt`.",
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
                "Đọc tệp text/JSON/CSV/XML/DOCX/XLSX/PDF/ảnh. Hỗ trợ `query`, `sheet`, `page_start`/`page_end`, `summarize=true`."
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
            "description": "Ghi UTF-8 vào tệp dữ liệu/đầu ra (`/app/output/*`). Script Python cần chạy ngay thì gọi `exec_python`.",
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
                "Sửa 1 hoặc nhiều đoạn duy nhất trong tệp bằng tìm-thay chính xác (`target`/`replacement` hoặc `edits=[{target,replacement}]`). "
                "Tùy chọn `verify_cmd`."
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
            "description": "Xem 1 ảnh (không PDF). Tùy chọn `crop={x,y,w,h}` 1:1 soi dấu/số nhỏ. Nhiều ảnh ưu tiên `extract_vision`.",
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
                "Desktop HTTP `http://gui.local:8000` (ảnh 1280x720 + lưới + `S#->S#`). "
                "Đơn lẻ dùng `\"action\"`; gom >=2 bước dùng mảng `\"actions\"` (không chuỗi, không kèm `wait`/`screenshot` cuối). "
                "Trong `\"actions\"` BẮT BUỘC dùng `\"type\"` (không `\"action\"`); "
                "`scroll` chỉ `x,y,dy` (`[-10,10]`, `!=0`, không `dx`), `key` dùng `\"keys\"`, `wait` dùng `\"seconds\"`."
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
                "Màn hình X11 `DISPLAY=:99` (ảnh có lưới + `S#->S#`). Đơn lẻ dùng `action`, gom >=2 bước dùng `actions=[{'action':...}]` "
                "(tự chụp ảnh cuối). Cấm `pkill Xvfb` / xóa `/tmp/.X99-lock`."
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
            "description": "Ghim ngắn (<=1200 ký tự) quy tắc/trạng thái giữ qua nén. Cùng `key` ghi đè; `delete=true` để xóa.",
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
            "description": "Chạy song song 2–4 lệnh bash độc lập (tự giới hạn CPU/RAM). Log dài lưu `/tmp/work/outputs/cmd_*.txt`.",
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
            "description": "Chạy nền 1 lệnh nặng (`setsid`). Log lưu `/tmp/work/jobs/j*.out`, tự báo khi xong.",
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
            "description": "Xem trạng thái và 20 dòng cuối log của tác vụ nền (`/tmp/work/jobs/j*.out`).",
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
            "description": "Dừng tác vụ nền theo `job_id` (vd: `j1`) kèm tiến trình con.",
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
            "description": "Kết thúc tác vụ sau khi harness kiểm tra SHA-256 dữ liệu gốc và định dạng `/app/output`.",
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
    """Build a lean, surface-aware system prompt to avoid sending unused rules every step."""
    kit_lines = [
        "5. **Hàm Python trong `/tmp/vnpt_kit.py`** (CHỈ gọi bên trong `exec_python`, KHÔNG phải tool trực tiếp — cấm gọi `read_pdf`/`read_xlsx_sheets` làm tool; thiếu `openpyxl`/`pypdf`/`PIL`/`requests`/`pandas`/`numpy`; `/tmp` đã ở `sys.path`):",
        "   - Tệp: `read_pdf`, `read_docx`, `read_xml`, `read_json`, `write_json`, `search_files`, `read_table`→`list[dict]`, `read_xlsx_sheets`→`dict[sheet->{headers,rows}]` (KHÔNG slice trực tiếp như list), `update_xlsx_cells`, `write_xlsx(..., recalc=True)`, `recalc_xlsx`, `write_csv`, `read_file` (không ảnh).",
        "   - VN: `parse_vn_date`, `parse_vn_number`, `normalize_nfc`, `strip_vn_accents`, `match_vn_entity(text,cands)`, `detect_vn_encoding`, `auto_decode_vn(s)->(text,enc)`, `tcvn3_to_unicode`, `vni_to_unicode`.",
        "   - Trạng thái: `save_state(key, obj)->str`, `load_state(key, default=None)->Any` (`plan`/`checklist` → `/tmp/work/<key>.json`), `save_plan(name, rows)->str` (`rows`: `list[dict(id, baseline, target)|dict(id, skip)]`), `apply_plan(name, write_fn, read_fn)->dict` (khóa `written/skipped/refused/failed`; bỏ qua nếu live==target, từ chối nếu live!=baseline), `enum_of(rows, field)->list[str]`, `assert_enum(rows, field, literal)->literal` (ValueError nếu không thuộc giá trị quan sát), `load_session(path='/app/.session')->HttpSession`.",
    ]
    if has_web_api:
        kit_lines.append(
            "   - Web/HTML: `http_forms(html)->list[dict]` (mỗi phần tử có `action`/`method`/`enctype`/`fields`, không `inputs`; KHÔNG index `http_forms(html)['fields']` trực tiếp), `discover_write_endpoints(js_or_html)->list[dict]`, `extract_tables(html)` (dòng là `dict`), "
            "`HttpSession(cookie=..., base_url=...)` (hoặc `cookies=`; `.from_session_file('/app/.session')` / `from_session`, `.cookies`/`.cookies.get_dict()`, tự nhớ `base_url` sau lần gọi URL tuyệt đối đầu; "
            "`get`/`head`/`post_form`→`(st,str)`; `get_json`/`post_json`/`put_json`/`patch_json`/`delete_json`→`(st,data)`; "
            "`get_many(urls, max_workers=6)` tải song song nhiều trang; `post_many(specs, max_workers=4)` ghi song song nhiều mục; "
            "`get_all_pages(url, items_key='items', limit=100, max_pages=100, params=None)`→`(st,list)`; `pager_info(html)->dict|None` (`page`,`pages`,`total:str`; HTML phân trang: `get_many` qua `page=1..pages`); ghi gần-trùng lần 2xx trước bị `NEAR_DUPLICATE_SKIP` (HTTP 409) trừ khi `allow_duplicate=True`). Tắt: `http_get`/`http_post_form`/`http_post_json`/`get_json`/`post_json` (nhận `session=`)."
        )
    parts = [
        "Kỹ sư AI tự chủ VNPT Track 2 (Linux, `/app`, xuất `/app/output/`).",
        "1. **Dữ liệu gốc:** chỉ đọc `/app/files`, `/app/du_lieu_cu`, `/app/backup`; chỉ ghi `/app/output/`.",
        "2. **Kế hoạch (`pin_fact(key='plan', ...)`):** ghim kế hoạch toàn bài ngắn gồm nguồn + quy tắc ngoại lệ, kênh ghi/queue `N` mục, sanity-check số học trước khi commit và read-back xác minh.\n"
        "   - **Nhịp 3 pha:** (1) gom đọc/OCR song song → (2) tính bằng 1 script `exec_python` (`save_plan('plan', rows)` đóng băng baseline→target 1 lần, nhiều mục thêm `checklist` mặc định `\"pending\"`; điều kiện loại trừ viết thành `skip` trong plan và so trạng thái bằng `assert_enum`) → (3) ghi bằng `apply_plan` (không tính lại % trên giá trị live) + read-back sớm; tới ~35–40% quỹ thời gian phải dừng đọc/phân trang để chạy batch write + read-back sớm. Gom nhiều tool call độc lập trong 1 lượt thay vì tách lẻ.",
        "3. **Code-as-Action:** chạy thẳng `exec_python` (tránh `write_file` rồi copy lại, tránh `python3 -c`, không `cat /tmp/work/outputs/cmd_*.txt`). Đọc 1 tệp >=3 lần thì chuyển sang `exec_python`.",
        "   - Với tác vụ sắp xếp tệp/log/audit: tuân đúng tên tệp đích trong yêu cầu (không tự thêm tiền tố nếu không được yêu cầu), quét đủ mọi định dạng (.pdf/.png/.xlsx/.csv/.txt/.docx/.xml) và phân tích trường có cấu trúc thay vì lọc chuỗi thô.",
    ]
    if has_docs_or_images:
        parts.append(
            "4. **OCR song song:** nhiều ảnh/PDF scan gọi `extract_vision(paths=[...])` 1 lượt (lưu `/tmp/work/ocr/*.txt`; nguồn ở `/tmp/work/ocr/index.json` qua `vnpt_kit.ocr_index()`, không OCR lặp). "
            "Tên riêng/dấu thanh dễ nhầm: đối chiếu với danh sách/DB bằng `match_vn_entity` và soi 1:1 bằng `view_image(crop=...)` khi lệch dấu."
        )
    parts.append("\n".join(kit_lines))
    parts.append(
        "6. **`/tmp/work/`:** tra `read_file(path, query=...)` thay vì lặp việc: "
        "`/tmp/work/history.jsonl` | `/tmp/work/outputs/cmd_*.txt` | `/tmp/work/ocr/*.txt` | `/tmp/work/jobs/j*.out` | `/tmp/work/writes.jsonl`."
    )
    ops: list[str] = []
    if has_parallel:
        ops.append("- Song song/nền: `run_parallel`, `start_job`/`check_jobs`/`kill_job`.")
    if has_web_api:
        ops.append("- Web/API: bám `api_map`, so `len(items)==total`; trước khi đoán `PUT`/`POST` REST hãy kiểm tra `discover_write_endpoints`/`http_forms` hoặc handler JS; HTTP 405 kiểm tra `Allow`, 415 cần helper JSON; timeout ghi thì `GET` kiểm tra trước.")
    if has_gui_api or has_x11:
        ops.append("- GUI: lưới 100px + chữ thập đỏ; theo dõi `[MÀN HÌNH: S#->S#]` và `diff%`. Ghim `key='policy'`, `key='plan'`, `key='gui_state'`; không lặp thao tác `(KHÔNG đổi)`/`(LẶP S#)`.")
        ops.append("- Menu/dropdown: mở và chọn mục trong cùng 1 mảng `actions` (menu đóng giữa 2 lượt). Bảng + nút ghi: KHÔNG gộp click chọn dòng + click nút ghi cùng 1 batch khi chưa thấy mã bản ghi đổi ở khung chi tiết.")
    if has_gui_api:
        ops.append("- `gui_desktop`: đơn lẻ dùng `\"action\"`, trong `actions` dùng `\"type\"`; `scroll` chỉ `x,y,dy` (`[-10,10]`, `!=0`, không `dx`), `key` dùng `\"keys\"` (cấm `Ctrl+Plus`/`-`), `wait` dùng `\"seconds\"`.")
    if has_x11:
        ops.append("- `x11_gui`: `actions=[{\"action\":...}]`; cấm `pkill Xvfb`/xóa `/tmp/.X99-lock`.")
    if ops:
        parts.append("7. **Thao tác:**\n   " + "\n   ".join(ops))
    parts.append("8. **Read-back trước `finish`:** kiểm trạng thái thật (API/UI), công thức `.xlsx` (không `None`), NFC, đủ mục. Luôn gọi tool mỗi lượt.")
    parts.append("9. **Chống bịa:** không tự điền suy đoán cho mục chưa xác minh/chưa ghi thật; ghi rõ trạng thái thiếu kèm lý do.")
    return "\n".join(parts)


SYSTEM_PROMPT = build_system_prompt(has_gui_api=True, has_x11=True, has_parallel=True)
