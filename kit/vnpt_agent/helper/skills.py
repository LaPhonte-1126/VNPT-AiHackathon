"""Compact surface- and file-type-aware skill snippets injected statically at step 1
(preserving prefix cache) plus lightweight runtime hints for mid-task events.
"""
from __future__ import annotations

import re
from typing import Any

# Each snippet stays tight (<= ~380 chars) so fixed prompt overhead remains lean.
SKILLS: dict[str, str] = {
    "gui_api": (
        "[SKILL gui_api] Lập `Hàng đợi`+`Chuỗi mẫu` trong `plan`. Dò 1 mục chốt luồng, lặp `N-1` mục bằng `actions` "
        "(`URL`/`Ctrl+F`, bỏ `screenshot` cuối; không gộp mù dropdown+Submit). Ghim `policy` 1 lần; read-back trạng thái thật."
    ),
    "x11_gui": (
        "[SKILL x11_gui] Lập `Hàng đợi`+`Chuỗi mẫu`. Bảng dày: `xdotool` chụp `/tmp/r*.png` rồi `extract_vision(paths=[...])` 1 lượt. "
        "Lặp bằng `actions` (`URL`/`Ctrl+F`, bỏ `screenshot` cuối; không gộp mù dropdown+Submit). Ghim `policy` 1 lần; cấm `pkill Xvfb`."
    ),
    "web_api": (
        "[SKILL web_api] Bám `api_map` + `vnpt_kit.load_session()`. "
        "Form: `http_forms(html)` (`fields`); bảng: `extract_tables(html)` (`dict`). "
        "Phân trang `get_all_pages`, kiểm `len(items)==total`. Không gửi lại ghi đã OK."
    ),
    "excel": (
        "[SKILL excel] Dùng `vnpt_kit.read_table`, `read_xlsx_sheets`, `update_xlsx_cells`, `write_xlsx(..., recalc=True)`, `recalc_xlsx`. "
        "Kiểm công thức đã tính (không `None`, không `#REF!/#DIV/0!/#VALUE!/#NAME?`)."
    ),
    "pdf_ocr": (
        "[SKILL pdf_ocr] PDF text dùng `vnpt_kit.read_pdf`. PDF scan/>=2 ảnh gọi `extract_vision(paths=[...])` 1 lượt."
    ),
    "doc_xml_vn": (
        "[SKILL doc_xml_vn] `.docx`/`xml`: `read_docx`/`read_xml`. Mã Việt cũ: `auto_decode_vn`/`tcvn3_to_unicode`/`vni_to_unicode`; chuẩn hóa `normalize_nfc`, `parse_vn_date`, `parse_vn_number`."
    ),
    "logs_bulk": (
        "[SKILL logs_bulk] Lọc log/CSV/JSONL lớn bằng 1 script `exec_python`; kiểm múi giờ (UTC vs UTC+7), mã hóa, trùng lặp."
    ),
}

_VISUAL_INSPECT_RE = re.compile(
    r"con\s*dấu|chữ\s*ký|chứng\s*từ|ảnh\s*(?:đính\s*kèm|hóa\s*đơn|chứng\s*từ|biên\s*lai)|"
    r"mã\s*vạch|qr\s*code|biểu\s*đồ|đóng\s*dấu|stamp|signature|watermark",
    re.IGNORECASE,
)


def needs_visual_detail(instruction: str) -> bool:
    """True when the task explicitly requires inspecting visual cues (stamps, signatures, charts)."""
    return bool(_VISUAL_INSPECT_RE.search(instruction or ""))


def select_skills(
    *,
    dossier: dict[str, Any],
    instruction: str,
    api_map: str = "",
) -> list[str]:
    """Select compact ordered skill keys once at step 1 from container dossier and instruction."""
    keys: list[str] = []
    probed = bool(dossier.get("probed"))
    has_gui_api = bool(dossier.get("has_gui_api")) if probed else False
    has_x11 = bool(dossier.get("has_x11")) if probed else False
    files = [str(f).lower() for f in (dossier.get("files") or [])]
    schema = str(dossier.get("schema") or "")
    inst_low = (instruction or "").lower()

    if has_gui_api:
        keys.append("gui_api")
    if has_x11:
        keys.append("x11_gui")
    if api_map or any(k in inst_low for k in ("api", "http://", "https://", "session", "endpoint", "portal", "web")):
        if not (has_gui_api and not api_map):
            keys.append("web_api")

    if any(f.endswith((".xlsx", ".xls")) for f in files) or any(k in inst_low for k in ("excel", ".xlsx", "sheet", "công thức")):
        keys.append("excel")
    if (
        any(f.endswith(".pdf") for f in files)
        or len(dossier.get("images") or []) >= 2
        or "SCANNED" in schema
        or any(k in inst_low for k in (".pdf", "ocr", "ảnh chứng từ", "hóa đơn scan"))
    ):
        keys.append("pdf_ocr")
    if (
        any(f.endswith((".docx", ".xml")) for f in files)
        or any(k in inst_low for k in ("tcvn", "vni", "mã cũ", "chữ việt", ".docx", ".xml"))
    ):
        keys.append("doc_xml_vn")
    if (
        any(f.endswith((".log", ".jsonl", ".csv")) for f in files)
        or any(k in inst_low for k in ("nhật ký", "log", "timestamp", "timezone", "utc", "múi giờ"))
    ):
        keys.append("logs_bulk")

    # Preserve order, deduplicate.
    seen: set[str] = set()
    return [k for k in keys if k in SKILLS and not (k in seen or seen.add(k))]


def render_skill_block(skill_keys: list[str]) -> str:
    """Format selected skills into a compact static prompt section."""
    lines = [SKILLS[k] for k in skill_keys if k in SKILLS]
    return "\n".join(lines)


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
