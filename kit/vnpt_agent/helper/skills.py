"""Progressive-disclosure skills: 4 surface modules injected once into the first user turn.

The `system` prompt stays fixed for the whole episode (prefix-cache friendly). Surface-specific
`/tmp/vnpt_kit.py` contracts and playbooks live here and are appended to `user_intro` at step 1
(deduped, ordered). If a new file type appears later, `detect_runtime_skills` lets the agent loop
add a single pinned `user` note per module (never mutating `messages[0]`).

Modules: `skill_web_api`, `skill_files_vn`, `skill_ocr`, `skill_gui`.
"""
from __future__ import annotations

import re
from typing import Any

SKILL_KEYS: tuple[str, ...] = ("skill_web_api", "skill_files_vn", "skill_ocr", "skill_gui")

# Legacy (pre-Wave 18B) keys still accepted by `render_skill_block`.
_LEGACY_KEYS: dict[str, str] = {
    "web_api": "skill_web_api",
    "excel": "skill_files_vn",
    "doc_xml_vn": "skill_files_vn",
    "logs_bulk": "skill_files_vn",
    "pdf_ocr": "skill_ocr",
    "gui_api": "skill_gui",
    "x11_gui": "skill_gui",
}


def skill_web_api() -> str:
    """Web/HTML/HTTP helpers of `/tmp/vnpt_kit.py` + API playbook."""
    return (
        "[SKILL skill_web_api] Bám `api_map` + `load_session()`; so `len(items)==total`; kiểm tra `discover_write_endpoints`/`http_forms`/JS trước khi đoán PUT/POST; "
        "405 kiểm tra `Allow`, 415 dùng JSON helper, timeout thì GET read-back, không gửi lại ghi đã OK.\n"
        "KHÔNG dùng `/app/.session` làm Netscape jar cho `curl -b`/`--cookie`; đó là raw Cookie header. Dùng `curl -H \"Cookie: $(cat /app/.session)\"` hoặc "
        "`vnpt_kit.HttpSession.from_session_file('/app/.session')`.\n"
        "   - Web/HTML: `http_forms(html)->list[dict]` (có `action`/`method`/`enctype`/`fields`), "
        "`discover_write_endpoints(js_or_html)->list[dict]`, `extract_tables(html)->dict`.\n"
        "   - HTTP: `HttpSession(cookie=..., base_url=...)`/`.from_session_file('/app/.session')`; "
        "`get/head/post_form`→`(st,str)`, `get_bytes`→`(st,bytes)`, `download`→`(st,path)`, "
        "`get_json/post_json/put_json/patch_json/delete_json`→`(st,data)`.\n"
        "   - Kế hoạch: `save_plan(name, [{\"id\":..., \"baseline\":..., \"target\":...} | {\"id\":..., \"skip\":\"lý do\"}])`.\n"
        "PDF/XLSX/ảnh dùng `download`/`get_bytes`, không dùng `get`. "
        "`get_many` tải song song; `post_many` ghi song song; `get_all_pages` phân trang; "
        "`pager_info(html)->dict|None`; trùng/rất trùng tự skip (`allow_duplicate=True` để ghi lại). "
        "Tắt helper cũ `http_get/http_post_form/http_post_json/get_json/post_json`."
    )


def skill_files_vn() -> str:
    """File readers/writers (xlsx/docx/xml/pdf/csv/log) + Vietnamese text helpers."""
    return (
        "[SKILL skill_files_vn] Tuân đúng tên tệp đích trong yêu cầu (không tự thêm tiền tố), quét đủ mọi định dạng (.pdf/.png/.xlsx/.csv/.txt/.docx/.xml), "
        "phân tích trường có cấu trúc thay vì lọc chuỗi thô; log/CSV/JSONL lớn lọc bằng 1 script `exec_python`, kiểm múi giờ (UTC vs UTC+7), mã hóa, trùng lặp.\n"
        "   - Tệp: `read_pdf`, `read_docx`, `read_xml`, `read_json`, `write_json`, `search_files`, `read_table`→`list[dict]`, "
        "`read_xlsx_sheets`→`dict[sheet->{max_row,max_col,cells,formulas,merged_cells}]`; dùng `read_table(path)->list[dict]` hoặc `openpyxl` khi đã cài để đọc dạng row-dict, "
        "`update_xlsx_cells`, `write_xlsx(..., recalc=True)`, `recalc_xlsx`, `write_csv`, `read_file` (không ảnh). "
        "Kiểm công thức đã tính (không `None`, không `#REF!/#DIV/0!/#VALUE!/#NAME?`).\n"
        "   - VN: `parse_vn_date`, `parse_vn_number`, `normalize_nfc`, `strip_vn_accents`, `match_vn_entity(text,cands)`, `detect_vn_encoding`, "
        "`auto_decode_vn(s)->(text,enc)`, `tcvn3_to_unicode`, `vni_to_unicode`."
    )


def skill_ocr() -> str:
    """Parallel OCR playbook for images/scanned PDFs."""
    return (
        "[SKILL skill_ocr] `extract_vision(paths=[...])` là gọi tool trực tiếp (không qua `/tmp/vnpt_kit.py`, không `from vnpt_kit import extract_vision`); "
        "nhiều ảnh/PDF scan gọi 1 lượt, lưu `/tmp/work/ocr/*.txt`. `vnpt_kit.ocr_index()` trả "
        "`{\"by_source\": {src_path: [{page, ocr_path, label, kind, tier, chars}, ...]}, \"by_ocr_path\": {ocr_txt_path: {source_path, page, label, kind, tier, chars}}}`. "
        "Chỉ dùng `high_precision=True` cho ảnh chữ viết tay, đóng dấu, mờ hoặc chữ số nhỏ; PDF in sạch hàng loạt dùng mặc định `False` để tránh 429. "
        "PDF có text dùng `read_pdf`. Tên riêng/dấu thanh dễ nhầm: đối chiếu danh sách/DB bằng `match_vn_entity` và soi 1:1 bằng `view_image(crop=...)` khi lệch dấu."
    )


def skill_gui(*, has_gui_api: bool = True, has_x11: bool = True) -> str:
    """GUI playbook (HTTP `gui_desktop` and/or X11); schema contract stays in the fixed core."""
    mode = "gui_desktop" if has_gui_api else "x11_gui"
    both = " + `x11_gui`" if (has_gui_api and has_x11) else ""
    extra = " Bảng dày: chụp `xdotool` `/tmp/r*.png` rồi `extract_vision(paths=[...])` 1 lượt." if has_x11 else ""
    return (
        f"[SKILL skill_gui] ({mode}{both}) Lập `Hàng đợi`+`Chuỗi mẫu` trong `plan`: dò 1 mục chốt luồng, lặp `N-1` mục bằng `actions` (`URL`/`Ctrl+F`, bỏ `screenshot` cuối). "
        "Lưới 100px + chữ thập đỏ; theo dõi `[MÀN HÌNH: S#->S#]` và `diff%`; không lặp thao tác `(KHÔNG đổi)`/`(LẶP S#)`. "
        "Menu/dropdown: mở và chọn mục trong cùng 1 mảng `actions` (menu đóng giữa 2 lượt); bảng + nút ghi: KHÔNG gộp click chọn dòng + click nút ghi cùng 1 batch khi chưa thấy mã bản ghi đổi ở khung chi tiết. "
        "Ghim `key='policy'`, `key='plan'`, `key='gui_state'` 1 lần; read-back trạng thái thật." + extra
    )


_SKILL_FACTORIES = {
    "skill_web_api": skill_web_api,
    "skill_files_vn": skill_files_vn,
    "skill_ocr": skill_ocr,
    "skill_gui": skill_gui,
}

# Default full texts, kept for backward compatibility (`SKILLS[...]`).
SKILLS: dict[str, str] = {k: fn() for k, fn in _SKILL_FACTORIES.items()}

_VISUAL_INSPECT_RE = re.compile(
    r"con\s*dấu|chữ\s*ký|chứng\s*từ|ảnh\s*(?:đính\s*kèm|hóa\s*đơn|chứng\s*từ|biên\s*lai)|"
    r"mã\s*vạch|qr\s*code|biểu\s*đồ|đóng\s*dấu|stamp|signature|watermark",
    re.IGNORECASE,
)
_FILE_EXT_RE = re.compile(r"[\w./~-]+\.(xlsx|xls|docx|xml|pdf|png|jpe?g|webp|gif|csv|jsonl|log)\b", re.IGNORECASE)
_FILES_EXT = frozenset({"xlsx", "xls", "docx", "xml", "pdf", "csv", "jsonl", "log"})
_OCR_EXT = frozenset({"pdf", "png", "jpg", "jpeg", "webp", "gif"})


def needs_visual_detail(instruction: str) -> bool:
    """True when the task explicitly requires inspecting visual cues (stamps, signatures, charts)."""
    return bool(_VISUAL_INSPECT_RE.search(instruction or ""))


def select_skills(
    *,
    dossier: dict[str, Any],
    instruction: str,
    api_map: str = "",
) -> list[str]:
    """Select ordered, deduplicated module keys once at step 1 from container dossier and instruction."""
    probed = bool(dossier.get("probed"))
    has_gui = (bool(dossier.get("has_gui_api")) or bool(dossier.get("has_x11"))) if probed else False
    has_gui_api = bool(dossier.get("has_gui_api")) if probed else False
    files = [str(f).lower() for f in (dossier.get("files") or [])]
    schema = str(dossier.get("schema") or "")
    inst_low = (instruction or "").lower()

    picked: set[str] = set()
    if api_map or any(k in inst_low for k in ("api", "http://", "https://", "session", "endpoint", "portal", "web")):
        if not (has_gui_api and not api_map):
            picked.add("skill_web_api")
    if (
        any(f.endswith((".xlsx", ".xls", ".docx", ".xml", ".pdf", ".csv", ".jsonl", ".log")) for f in files)
        or any(
            k in inst_low
            for k in ("excel", ".xlsx", "sheet", "công thức", "tcvn", "vni", "mã cũ", "chữ việt", ".docx", ".xml", ".pdf",
                      "nhật ký", "log", "timestamp", "timezone", "utc", "múi giờ")
        )
    ):
        picked.add("skill_files_vn")
    if (
        any(f.endswith(".pdf") for f in files)
        or len(dossier.get("images") or []) >= 2
        or "SCANNED" in schema
        or any(k in inst_low for k in (".pdf", "ocr", "ảnh chứng từ", "hóa đơn scan"))
    ):
        picked.add("skill_ocr")
    if has_gui:
        picked.add("skill_gui")
    return [k for k in SKILL_KEYS if k in picked]


def render_skill_block(skill_keys: list[str], *, has_gui_api: bool = True, has_x11: bool = True) -> str:
    """Format selected modules (legacy keys accepted, deduped, canonical order) into one static block."""
    wanted = {_LEGACY_KEYS.get(k, k) for k in skill_keys}
    lines = [
        skill_gui(has_gui_api=has_gui_api, has_x11=has_x11) if k == "skill_gui" else SKILLS[k]
        for k in SKILL_KEYS
        if k in wanted
    ]
    return "\n".join(lines)


def detect_runtime_skills(text: str, injected: set[str] | frozenset[str] = frozenset()) -> list[str]:
    """Modules newly relevant to file types named in `text` (tool output) and not yet in `injected`."""
    exts = {m.group(1).lower() for m in _FILE_EXT_RE.finditer(text or "")}
    picked: set[str] = set()
    if exts & _FILES_EXT:
        picked.add("skill_files_vn")
    if exts & _OCR_EXT:
        picked.add("skill_ocr")
    return [k for k in SKILL_KEYS if k in picked and k not in injected]


def match_runtime_skill_hint(
    *,
    is_gui: bool,
    diff_pct: float | None,
    micro_diff_streak: int,
    has_gui_api: bool,
) -> str:
    """Return a concise one-shot transient hint when a runtime GUI stall/micro-diff occurs."""
    if not is_gui or diff_pct is None or diff_pct >= 2.0:
        return ""
    if micro_diff_streak >= 2:
        mode = "gui_desktop" if has_gui_api else "x11_gui"
        return (
            f"[GỢI Ý {mode} — diff={diff_pct:.1f}% liên tiếp {micro_diff_streak} lần]: "
            "Thao tác quanh tâm chữ thập ĐỎ chưa đổi màn hình thật. "
            "Thử `Ctrl+F`/nhảy URL, dùng `Tab`/`Enter`, hoặc căn lại tọa độ trên lưới vàng 100px."
        )
    return (
        f"(Lưu ý: màn hình chỉ đổi {diff_pct:.1f}% — kiểm tra xem đã chuyển trang thật chưa và xem tâm chữ thập ĐỎ trên lưới tọa độ.)"
    )
