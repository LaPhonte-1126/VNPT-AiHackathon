"""Kỹ năng progressive-disclosure cho lập kế hoạch tác vụ VNPT agent."""
from __future__ import annotations

SKILL_KEYS: tuple[str, ...] = ("web_api", "files_vn", "ocr", "gui")

_WEB_HINTS = ("http://", "https://")
_FILE_EXTS = (".xlsx", ".xls", ".csv", ".docx", ".xml", ".json", ".log", ".txt", ".pdf")
_OCR_EXTS = (".pdf", ".png", ".jpg", ".jpeg", ".webp", ".gif")

_SKILL_TEXTS: dict[str, str] = {
    "web_api": """\
[SKILL: web_api]
Lấy cookie từ file session qua HttpSession.from_session_file('/app/.session'), gửi dưới dạng raw header Cookie. KHÔNG dùng `curl -b /app/.session`; thay bằng `curl -H "Cookie: $(cat /app/.session)"`.
Kiểu trả về vnpt_kit: get/head/post/post_form/put/patch/delete/get_bytes -> (status: int, raw: bytes) (decode `.decode('utf-8','replace')` hoặc `decode_vn_bytes(raw)[0]`); get_json/delete_json -> (status: int, data); post_json/put_json/patch_json -> (status: int, raw: bytes); s.download(url, dest) -> dest: str (phương thức `s.download` trên `HttpSession`, không phải `vnpt_kit.download(...)`; ném OSError nếu không 2xx).
Lưu ý xác nhận 2 bước: nhiều web app trả HTTP 200 kèm trang HTML <form> thay vì ghi ngay — KHÔNG bỏ qua body trả về (`st, _ = s.post(...)`), KHÔNG gửi lại POST mù khi thấy <form>; hãy đọc body/THÔNG BÁO phản hồi VÀ đọc lại danh sách/CSDL trước khi quyết định gửi lại (server có thể đã lưu rồi render lại form), chỉ gửi form xác nhận khi trạng thái thực vẫn chưa đổi. Trước khi ghi batch/bản ghi, luôn kiểm tra bản ghi tồn tại theo mã tài liệu/tham chiếu (idempotent) để không ghi trùng.
Trước khi gọi s.post(...), luôn kiểm tra vk.http_forms(html) / vk.discover_write_endpoints(html) thay vì đoán URL và không bọc s.post trong try/except nuốt lỗi HTTP.
Mẫu gọi chính xác trong container: `import sys; sys.path.insert(0, '/tmp'); import vnpt_kit as vk; s = vk.HttpSession.from_session_file('/app/.session', base_url='http://host:port'); st, raw = s.get('/path')`; không có `vk.get(...)`, thuộc tính cookie là `s.cookie` (không phải `s.cookies`). Dùng `s.post_json(url, data)` cho JSON body (`s.post(url, body=...)` chỉ nhận `body=`, không nhận `data=`/`json=`).
Trước khi đoán endpoint ghi, luôn gọi discover_write_endpoints(text) / http_forms(html) / xem JS; extract_tables(html) trả về list[list[dict[str,str]]].
Quy tắc lỗi: HTTP 405 kiểm tra header Allow; HTTP 415 dùng *_json; timeout hoặc status 0 -> GET read-back (không bao giờ gửi lại ghi mù); idempotent skip tránh ghi trùng (allow_duplicate=True chỉ khi cố ý ghi đè). idempotent_skip trả status=0 + {"idempotent_skip": True, "http_sent": False}; kiểm tra DB/UI trước khi truyền allow_duplicate=True, không coi status=0 kèm idempotent_skip là crash mạng.
Phân trang: get_all_pages(url, params=..., page_param='page') hoặc pager_info(html); luôn kiểm tra len(items) == total khi API báo total.
Luồng ghi: lọc/ràng buộc phạm vi cẩn thận từ chính sách trước khi ghi, cập nhật pin_fact(key='plan', ...) với danh sách mục [ ]/[x] cùng save_plan(key, items), thực thi apply_plan(plan_path, apply_fn), xem plan_summary(), và sau mỗi ghi 2xx luôn GET đọc lại trạng thái/số lượng thực; chỉ đảo [ ]→[x] sau khi POST/write và GET đọc lại đều thành công.
**Ghi snapshot trước khi thay đổi:** luôn ghi lại trạng thái gốc (`before`) trước khi thực hiện POST/write — chụp body/hash để so sánh diff/classification sau khi ghi, thay vì đọc đè lên DB/temp files đã ghi đè.
Gom tải dữ liệu: dùng 1 script với `s.get_many` để tải toàn bộ danh sách thư/đính kèm/bảng thay vì đọc rời từng mục mỗi lượt.
""",
    "files_vn": """\
[SKILL: files_vn]
Tuân theo tên file đầu ra và schema mục tiêu (KHÔNG thêm prefix hay file thừa trong /app/output); quét tất cả định dạng trong /app/files.
Phân tích có cấu trúc: read_xlsx_sheets(path) -> {sheet: {max_row, max_col, cells, formulas, merged_cells}}; read_table(path, sheet=None) -> list[dict]; read_docx(path) -> list[str]; read_xml(path, max_items=200) -> list[dict]; read_pdf(path, page_start=1, page_end=None) -> str; read_json/write_json/write_csv/search_files.
Container không có fitz/pymupdf; đọc PDF bằng vk.read_pdf(path), pypdf, pdfplumber, hoặc pdftoppm.
Sửa Excel: update_xlsx_cells(path, sheet, updates, out_path=None) để bảo toàn layout, sau đó recalc_xlsx(path) và kiểm tra lỗi công thức (#REF!, #DIV/0!, #VALUE!, #NAME?, None). Đọc .xlsx lớn dùng openpyxl.load_workbook(..., read_only=True) và thử script nặng trên slice nhỏ / kèm timeout.
LibreOffice headless không tính được `XLOOKUP`/`FILTER`/`UNIQUE` (hay sinh `#NAME?`), nên ưu tiên `VLOOKUP`, `INDEX/MATCH`, `SUMIFS`; khi đọc giá trị đã tính từ file có công thức thì kiểm tra `data_only=True`.
Vệ sinh VN/thời gian: decode_vn_bytes(raw) -> (text, enc), parse_vn_number(val), parse_vn_date(val), normalize_nfc(s), strip_vn_accents(s), match_vn_entity(text, candidates); luôn kiểm tra múi giờ (UTC vs UTC+7), mã hóa, trùng lặp, khoảng ngày và phạm vi chính sách trước khi tổng hợp.
Cột ghi chú viết tự do: in toàn bộ danh sách `unique(ghi_chu)` khác rỗng để đọc theo nghĩa trước khi lọc, không lọc mò bằng 1–2 từ khóa regex.
""",
    "ocr": """\
[SKILL: ocr]
PDF có văn bản nhúng: dùng vnpt_kit.read_pdf(path). PDF quét hoặc nhiều ảnh: gọi công cụ extract_vision(paths=[...]) TRỰC TIẾP (không gọi trong vnpt_kit, KHÔNG phải lệnh bash), gộp nhiều file trong 1 lệnh. Nếu pdftotext trả rỗng/chỉ \\f trên 1 PDF scan trong lô thì gọi extract_vision một lượt cho cả lô thay vì lặp pdftotext; với lô nhiều trang (>=6 trang), nên dùng high_precision=False trước (nhanh, ít 429), chỉ gọi lại high_precision=True cho vài trang báo [mờ]/[nghi ngờ dấu] hoặc lỗi nhỏ cần soi kỹ.
Giữ high_precision=False với PDF in sạch để tránh HTTP 429; chỉ bật True với văn bản tay, mờ, con dấu, xoay, chữ số nhỏ.
Kết quả lưu /tmp/work/ocr/*.txt và được index bởi vnpt_kit.ocr_index() trả về {"by_source": {src: [{page, ocr_path, label, kind, tier, chars}]}, "by_ocr_path": {ocr_txt: {...}}}.
Bỏ qua văn bản filler; chéo tên Việt/dấu/ID so với danh sách chủ/CSDL qua match_vn_entity; xem 1:1 chữ số mập mờ/con dấu/chữ ký/ô kiểm qua view_image(crop=...) (ít nhất 28px).
Kiểm tra chéo số học: đối chiếu `sum(dòng) == tổng cộng` trên chứng từ; nếu lệch hoặc có con dấu/chữ ký/dấu ✓✗, chạy lại `extract_vision(..., high_precision=True)` hoặc `view_image(crop=...)`.
""",
    "gui": """\
[SKILL: gui]
Chế độ: HTTP gui.local:8000 khi gui_backend == "gui_api", ngược lại X11 xdotool.
Trên bài GUI (cả X11 lẫn gui_api), luôn ưu tiên `gui_act` hơn lệnh `xdotool`/GUI thô trong `run_bash` vì `run_bash` không trả screenshot/diff%/gui_actions.
Trên bài GUI, thao tác qua gui_act tới đúng URL đã xác minh khi probe; KHÔNG tự đoán/đi IP nội bộ hoặc cổng chưa xuất hiện trong đề bài hoặc probe.
Hợp đồng gui_act(actions=[...]): mỗi item dùng "type" (KHÔNG dùng "action"); scroll cần integer dy != 0 (X11 clamp abs(dy) tối đa 20); key dùng "keys": [...]; wait nhận seconds hoặc ms (xử lý local trong Python); click/double_click/triple_click/move (chỉ X11)/drag (to_x,to_y)/type/screenshot/scroll_stitch. Luôn ưu tiên gui_act hơn curl/xdotool thủ công.
URL mở trong Chromium trên máy ảo có thể KHÔNG DNS-được từ `run_bash` - hãy tương tác qua `gui_act` (`http://gui.local:8000`), không `curl` URL app hay raw `/v1/action`. `scroll` `dy` phải là int khác 0 (X11 clamp abs(dy) tối đa 20); `key` lấy modifier trước rồi một phím cuối (X11 xdotool: `["ctrl","minus"]`; gui_api: `["ctrl","-"]`).
Quy tắc đếm/an toàn: probe 1 bản ghi trước để khóa luồng click chính xác, sau đó xử lý hàng còn lại hiệu quả; mở menu/dropdown VÀ chọn item trong CÙNG mảng actions (menu bị tắt giữa các lượt); KHÔNG kết hợp click dòng bảng VÀ nút ghi/chấm duyệt cùng batch trước khi khung chi tiết hiện thị ID bản ghi mục tiêu.
Nếu bắt buộc chạy script ngoài `gui_act`, phải xác minh trạng thái UI thật bằng screenshot (`view_image`) sau mỗi thao tác trước khi sang bản ghi tiếp theo hoặc ghi output cuối.
Nhắm tâm nút/ô nhập (tránh viền); nếu UI đang tải/spinner thì gọi `wait` thay vì bấm liên tục; đóng popup/modal chắn đường trước; khi bấm trượt hoặc nút nhỏ thì dùng `view_image(crop=...)` phóng to vùng nút để đọc lại tọa độ.
Khung chi tiết/bảng bị cắt: trên trình duyệt thử thu nhỏ (`ctrl+minus` / `ctrl+-`); trên app desktop không hỗ trợ zoom hãy kéo đúng thanh cuộn (`drag`, tránh kéo nền/văn bản) hoặc đổi kích thước cửa sổ; không lặp lại cùng thao tác sau khi báo `KHÔNG đổi / stuck=1` và không chụp qua `run_bash` rồi bỏ qua `view_image` trước khi ghi/chốt.
Trên app desktop có khung ảnh/chứng từ bị tràn: giữ cửa sổ vừa khít màn hình (tránh `windowmove` âm hoặc `windowsize` vượt màn hình làm lệch tọa độ và che nút); kéo thanh cuộn hết sang trái rồi hết sang phải (chụp 1 lượt, có thể phóng to bằng `view_image(crop=...)` hoặc `extract_vision`) và kiểm tra cả trường trống (`Chứng từ`/`Ghi chú`/`Trạng thái`) trước khi chốt quyết định cho từng bản ghi.
**Ghi snapshot trước khi sửa:** ghi lại trạng thái gốc (`before`) trước khi approve/reject/edit, đọc lại UI/DB sau khi thay đổi trước khi ghi đầu ra cuối cùng.
Điều hướng/xác thực: lưới 100px + phản hồi diff%; nếu màn hình không đổi, dùng Ctrl+F, nhảy URL, hoặc Tab/Enter thay vì lặp click cũ. Sau mỗi save/reject/approve hãy đọc lại trạng thái UI/CSDL thực. Không lặp cắt các góc trống lặp đi lặp lại; kiểm tra từng bản đã render một lần, quyết định theo chính sách, thực hiện lưu/chấp thuận/từ chối, rồi đọc lại UI/CSDL để xác thực. Bảng X11 đầy dọc: chụp screenshot và batch extract_vision(paths=[...]).
Sau khi bấm Lưu/Gửi/Duyệt trên form hoặc dialog, bắt buộc thấy phản hồi trạng thái thật trên màn hình (thông báo đã lưu, cột trạng thái đổi, hoặc mở lại bản ghi vẫn thấy giá trị mới) — không tự kết luận đã lưu chỉ vì vừa click.
Đọc PDF/trang dài nhanh bằng `scroll_stitch` hoặc thu nhỏ `ctrl+-` (2–3 lượt). Với bài duyệt nhiều đơn/bản ghi: xử lý cuốn chiếu từng bản ghi (đủ dữ liệu đơn 1 -> bấm Duyệt/Từ chối ngay và xác nhận trạng thái đã đổi -> mới sang đơn 2), không đọc hết toàn bộ rồi mới bấm.
Trước khi gọi `finish()`, kiểm chứng từng mục `[ ]` trong `[Kế hoạch đã ghim]` (pin_fact với key='plan') trực tiếp với UI/DB thật và chỉ đổi `[ ] -> [x]` sau khi đã xác minh.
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
