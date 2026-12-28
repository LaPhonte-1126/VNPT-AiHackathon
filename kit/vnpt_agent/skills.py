"""Kỹ năng progressive-disclosure cho lập kế hoạch tác vụ VNPT agent."""
from __future__ import annotations

SKILL_KEYS: tuple[str, ...] = ("web_api", "files_vn", "ocr", "gui")

_WEB_HINTS = ("http://", "https://")
_FILE_EXTS = (".xlsx", ".xls", ".csv", ".docx", ".xml", ".json", ".log", ".txt", ".pdf")
_OCR_EXTS = (".pdf", ".png", ".jpg", ".jpeg", ".webp", ".gif")

_SKILL_TEXTS: dict[str, str] = {
    "web_api": """\
[SKILL: web_api]
Dùng `import sys; sys.path.insert(0, '/tmp'); import vnpt_kit as vk; s = vk.HttpSession.from_session_file('/app/.session', base_url='http://host:port')` (cookie ở `s.cookie`, KHÔNG dùng `s.cookies`/`vk.get(...)`/`curl -b /app/.session`; curl dùng `-H "Cookie: $(cat /app/.session)"`).
Kiểu trả về: get/head/post/post_form/put/patch/delete/get_bytes -> `(status: int, raw: bytes)` (decode bằng `decode_vn_bytes(raw)[0]`); get_json/delete_json -> `(status: int, data)`; post_json/put_json/patch_json -> `(status: int, raw: bytes)` (`s.post` chỉ nhận `body=`, JSON dùng `s.post_json`); `s.download(url, dest) -> str` (ném OSError nếu không 2xx).
Trước khi ghi, luôn gọi `vk.http_forms(html)` / `vk.discover_write_endpoints(text)` / xem JS (không đoán URL, không bọc `s.post` trong try/except nuốt lỗi); `extract_tables(html)` trả `list[list[dict[str,str]]]`.
Xác nhận 2 bước & idempotent: POST trả HTTP 200 kèm HTML `<form>` KHÔNG có nghĩa là chưa lưu — đọc body/thông báo VÀ đọc lại danh sách/DB trước khi gửi lại (chỉ gửi xác nhận khi trạng thái thực chưa đổi). Luôn check tồn tại theo mã tham chiếu trước khi ghi batch; `idempotent_skip` trả `status=0` kèm `{"idempotent_skip": True, "http_sent": False}` (không phải lỗi mạng; chỉ truyền `allow_duplicate=True` khi DB/UI thực chưa đổi).
Quy tắc lỗi: 405 kiểm tra header `Allow`; 415 dùng `*_json`; timeout/status 0 -> GET read-back (không gửi lại mù). Phân trang: `get_all_pages(url, params=..., page_param='page')` hoặc `pager_info(html)`, kiểm tra `len(items) == total`.
Luồng ghi: ghi snapshot `before`, ghim `pin_fact(key='plan', ...)` (`[ ]/[x]`) kèm `save_plan`/`apply_plan`/`plan_summary`, sau mỗi ghi 2xx GET đọc lại thực tế rồi mới đổi `[ ] -> [x]`.
""",
    "files_vn": """\
[SKILL: files_vn]
Tuân theo tên file đầu ra và schema mục tiêu (KHÔNG thêm prefix hay file thừa trong /app/output); quét tất cả định dạng trong /app/files.
Phân tích có cấu trúc: read_xlsx_sheets(path) -> {sheet: {max_row, max_col, cells, formulas, merged_cells}}; read_table(path, sheet=None) -> list[dict]; read_docx(path) -> list[str]; read_xml(path, max_items=200) -> list[dict]; read_pdf(path, page_start=1, page_end=None) -> str; read_json/write_json/write_csv/search_files.
Container không có fitz/pymupdf; đọc PDF bằng vk.read_pdf(path), pypdf, pdfplumber, hoặc pdftoppm.
Sửa Excel: update_xlsx_cells(path, sheet, updates, out_path=None) để bảo toàn layout, sau đó recalc_xlsx(path) và kiểm tra lỗi công thức (#REF!, #DIV/0!, #VALUE!, #NAME?, None). Đọc .xlsx lớn dùng openpyxl.load_workbook(..., read_only=True) và thử script nặng trên slice nhỏ / kèm timeout.
LibreOffice headless không tính được `XLOOKUP`/`FILTER`/`UNIQUE` (hay sinh `#NAME?`), nên ưu tiên `VLOOKUP`, `INDEX/MATCH`, `SUMIFS`; khi đọc giá trị đã tính từ file có công thức thì kiểm tra `data_only=True`.
Vệ sinh VN/thời gian: decode_vn_bytes(raw) -> (text, enc), parse_vn_number(val), parse_vn_date(val), normalize_nfc(s), strip_vn_accents(s), match_vn_entity(text, candidates); luôn kiểm tra múi giờ (UTC vs UTC+7), mã hóa, trùng lặp, khoảng ngày và phạm vi chính sách trước khi tổng hợp.
""",
    "ocr": """\
[SKILL: ocr]
PDF có văn bản nhúng: dùng vnpt_kit.read_pdf(path). PDF quét hoặc nhiều ảnh: gọi công cụ extract_vision(paths=[...]) TRỰC TIẾP (không gọi trong vnpt_kit, KHÔNG phải lệnh bash), gộp nhiều file trong 1 lệnh. Nếu pdftotext trả rỗng/chỉ \\f trên 1 PDF scan trong lô thì gọi extract_vision một lượt cho cả lô thay vì lặp pdftotext; với lô nhiều trang (>=6 trang), nên dùng high_precision=False trước (nhanh, ít 429), chỉ gọi lại high_precision=True cho vài trang báo [mờ]/[nghi ngờ dấu] hoặc lỗi nhỏ cần soi kỹ.
Giữ high_precision=False với PDF in sạch để tránh HTTP 429; chỉ bật True với văn bản tay, mờ, con dấu, xoay, chữ số nhỏ.
Kết quả lưu /tmp/work/ocr/*.txt và được index bởi vnpt_kit.ocr_index() trả về {"by_source": {src: [{page, ocr_path, label, kind, tier, chars}]}, "by_ocr_path": {ocr_txt: {...}}}.
Bỏ qua văn bản filler; chéo tên Việt/dấu/ID so với danh sách chủ/CSDL qua match_vn_entity; xem 1:1 chữ số mập mờ/con dấu/chữ ký/ô kiểm qua view_image(crop=...) (ít nhất 28px).
""",
    "gui": """\
[SKILL: gui]
Chế độ: HTTP gui.local:8000 khi gui_backend == "gui_api", ngược lại X11 xdotool.
Luôn ưu tiên `gui_act(actions=[...])` hơn `curl`/raw `/v1/action`/`xdotool` trong `run_bash` (vì `run_bash` không trả ảnh lưới 100px, dấu `+` đỏ, `diff%`, `gui_actions`, và URL app trên VM có thể không DNS được từ bash). Chỉ thao tác đúng URL đã xác minh khi probe.
Hợp đồng `gui_act`: dùng `"type"` (không dùng `"action"`); `click`/`double_click`/`triple_click`/`move` (chỉ X11)/`drag` (`to_x,to_y`)/`type`/`key` (`keys:[...]`, X11: `["ctrl","minus"]`, gui_api: `["ctrl","-"]`)/`scroll` (int `dy != 0`, X11 clamp abs<=20)/`wait` (`seconds` hoặc `ms`)/`screenshot`/`scroll_stitch`.
Thao tác an toàn: ghi snapshot `before` và probe 1 bản ghi trước; mở menu/dropdown VÀ chọn mục trong CÙNG mảng `actions`; KHÔNG gộp click dòng bảng + nút duyệt/lưu trước khi khung chi tiết hiện đúng ID mục tiêu. Nhắm tâm nút; nếu đang tải hãy `wait`; đóng modal chắn trước; nút nhỏ/bấm trượt thì `view_image(crop=...)`.
Khung bị cắt/tràn: trình duyệt thử thu nhỏ (`ctrl+minus`/`ctrl+-`); app desktop giữ cửa sổ vừa màn hình (tránh `windowmove` âm/`windowsize` vượt màn hình), kéo đúng thanh cuộn (`drag`) trái→phải và kiểm tra cả trường trống trước khi chốt. Bảng X11 dài dọc: chụp screenshot và batch `extract_vision(paths=[...])`.
Chống kẹt & xác minh: đọc lưới 100px + `diff%`; nếu `KHÔNG đổi`/`stuck>=1`, đổi sang `Ctrl+F`, nhảy URL, `Tab/Enter` hoặc `scroll` thay vì lặp tọa độ cũ. Sau khi bấm Lưu/Gửi/Duyệt trên form hoặc dialog, bắt buộc thấy phản hồi trạng thái thật trên màn hình (thông báo đã lưu, cột trạng thái đổi, hoặc mở lại bản ghi vẫn thấy giá trị mới) — không tự kết luận đã lưu chỉ vì vừa click. Nếu buộc dùng script ngoài `gui_act`, phải `view_image` kiểm chứng sau mỗi thao tác.
Trước khi gọi `finish()`, đối chiếu từng mục `[ ]` trong `[Kế hoạch đã ghim]` (`pin_fact` key=`'plan'`) với UI/DB thật rồi mới đổi `[ ] -> [x]`.
""",
}


def select_skills(*, has_web: bool, gui_backend: str, app_files: list[str], probe_text: str, instruction: str) -> list[str]:
    text = f"{probe_text} {instruction}".lower()
    instr = instruction.lower()
    web_hint = any(h in text for h in _WEB_HINTS)
    strict_web = any(h in instr for h in ("http://", "https://", "api", "endpoint"))
    keys: list[str] = []
    if (has_web or web_hint) and not (gui_backend == "gui_api" and not strict_web):
        keys.append("web_api")
    if any(str(f).lower().endswith(_FILE_EXTS) for f in app_files) or any(ext in text for ext in _FILE_EXTS):
        keys.append("files_vn")
    if any(str(f).lower().endswith(_OCR_EXTS) for f in app_files) or any(ext in text for ext in _OCR_EXTS):
        keys.append("ocr")
    if gui_backend:
        keys.append("gui")
    return keys


def render_skill_block(skill_keys: list[str], *, gui_backend: str = "") -> str:
    wanted = set(skill_keys)
    ordered = [k for k in SKILL_KEYS if k in wanted]
    blocks = [_SKILL_TEXTS[k] for k in ordered]
    if "gui" in ordered:
        mode_line = "HTTP gui.local:8000" if gui_backend == "gui_api" else "X11 xdotool"
        blocks = [
            block.replace(
                "HTTP gui.local:8000 khi gui_backend == \"gui_api\", ngược lại X11 xdotool.",
                mode_line,
            )
            if block.startswith("[SKILL: gui]")
            else block
            for block in blocks
        ]
    return "\n\n".join(blocks)


_EXT_SKILL = {
    ".xlsx": "files_vn", ".xls": "files_vn", ".csv": "files_vn", ".docx": "files_vn",
    ".xml": "files_vn", ".log": "files_vn", ".jsonl": "files_vn",
    ".pdf": "ocr", ".png": "ocr", ".jpg": "ocr", ".jpeg": "ocr", ".webp": "ocr", ".gif": "ocr",
}


def detect_runtime_skills(text: str, injected: set[str] | frozenset[str] = frozenset()) -> list[str]:
    low = text.lower()
    found: list[str] = []
    for ext, skill in _EXT_SKILL.items():
        if ext in low and skill not in found:
            found.append(skill)
    if ("http://" in low or "https://" in low) and "web_api" not in found:
        found.append("web_api")
    return [k for k in SKILL_KEYS if k in found and k not in injected]
