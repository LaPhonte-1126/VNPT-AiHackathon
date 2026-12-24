"""Compact surface- and file-type-aware skill snippets injected statically at step 1
(preserving prefix cache) plus lightweight runtime hints for mid-task events.
"""
from __future__ import annotations

import re
from typing import Any

# Each snippet stays tight (<= ~380 chars) so fixed prompt overhead remains lean.
SKILLS: dict[str, str] = {
    "gui_api": (
        "[SKILL gui_api] Lưới 100px viền ngoài (nhãn vàng) + chữ thập ĐỎ tại click gần nhất. "
        "Pha 1: đọc quy chế 1 lần → ghim `policy`; chốt `plan` ghi `CẦN LÀM: [ ] ...` & `BỎ QUA: ...`. "
        "Pha 2: làm `[ ]->[x]`, ghi dần `answer.json` sau mỗi mục, xong hết gọi `finish`. "
        "Click trượt (`diff<2%`): `Ctrl+F → mã → Esc → Enter`; `scroll` `dy in [-10,10]!=0`, `key` dùng `keys=[...]`, cấm `Ctrl+Plus`/`-`."
    ),
    "x11_gui": (
        "[SKILL x11_gui] Lưới 100px (nhãn vàng gọn) + chữ thập ĐỎ tại click gần nhất. "
        "Pha 1: đọc yêu cầu → ghim `policy` & `plan` (`CẦN LÀM: [ ] ...` / `BỎ QUA: ...`). "
        "Pha 2: làm dứt điểm `[ ]->[x]`, ghi tăng dần `answer.json` sau mỗi mục, xong gọi `finish`. "
        "Gom `actions=[{'action':...}]` kèm `wait`; ưu tiên `Ctrl+F`/`Tab`/`Enter`/`Page_Down`. Cấm `pkill Xvfb` hoặc xóa `/tmp/.X*-lock`."
    ),
    "web_api": (
        "[SKILL web_api] Bám `api_map` và `vnpt_kit.HttpSession.from_session_file('/app/.session')`. "
        "Đọc form qua `http_forms(html)` (khóa `fields`) và bảng qua `extract_tables(html)` (dòng là `dict`). "
        "Phân trang bằng `get_all_pages` đối chiếu `len(items)==total`. Không gửi lại lệnh ghi đã OK; timeout thì `GET` kiểm tra trước."
    ),
    "excel": (
        "[SKILL excel] Không có `openpyxl`/`pandas` — dùng `vnpt_kit.read_table`, `read_xlsx_sheets`, `update_xlsx_cells`, `write_xlsx(..., recalc=True)`, `recalc_xlsx`. "
        "Trước `finish` kiểm tra giá trị công thức đã tính sẵn (không `None`, không `#REF!/#DIV/0!/#VALUE!/#NAME?`)."
    ),
    "pdf_ocr": (
        "[SKILL pdf_ocr] PDF có text dùng `vnpt_kit.read_pdf(path, page_start, page_end)`. "
        "PDF scan hoặc >=2 ảnh gọi `extract_vision(paths=[...])` 1 lượt song song (lưu `/tmp/work/ocr/*.txt`, không OCR lặp)."
    ),
    "doc_xml_vn": (
        "[SKILL doc_xml_vn] `.docx` dùng `vnpt_kit.read_docx(path)`, `.xml` dùng `vnpt_kit.read_xml(path)`. "
        "Chữ Việt cũ kiểm tra `auto_decode_vn` / `tcvn3_to_unicode` / `vni_to_unicode`; chuẩn hóa `normalize_nfc`, `parse_vn_date`, `parse_vn_number`."
    ),
    "logs_bulk": (
        "[SKILL logs_bulk] Tệp log/CSV/JSONL lớn lọc và tổng hợp bằng 1 script `exec_python` (không phân trang `read_file` thủ công); "
        "kiểm tra múi giờ (UTC vs UTC+7), mã hóa và trùng lặp trước khi xuất kết quả."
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
    if api_map or any(k in inst_low for k in ("api", "http://", "session", "endpoint", "đơn hàng", "tồn kho")):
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
        any(f.endswith((".log", ".jsonl")) for f in files)
        or any(k in inst_low for k in ("nhật ký", "log", "utc", "múi giờ", "lưu lượng"))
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
        if has_gui_api:
            return (
                f"[GỢI Ý MỞ LINK — diff={diff_pct:.1f}% liên tiếp {micro_diff_streak} lần]: "
                "Click gần tâm chữ thập rỗng ĐỎ chưa chuyển trang (chỉ đổi rất nhỏ). "
                "Với thẻ `<a>`/link chữ, thử `actions=[{'type':'key','keys':['ctrl','f']},{'type':'type','text':'MÃ_PHIẾU'},"
                "{'type':'key','keys':['esc']},{'type':'key','keys':['enter']},{'type':'wait','seconds':0.4}]`; "
                "nếu là hàng `<tr onclick>`/`<div>` không nhận `Enter`, chỉnh `(x, y)` theo lưới vàng viền ngoài."
            )
        return (
            f"[GỢI Ý X11 — diff={diff_pct:.1f}% liên tiếp {micro_diff_streak} lần]: "
            "Thao tác quanh tâm chữ thập ĐỎ chưa đổi màn hình thật. Kiểm tra lại tọa độ trên lưới vàng 100px hoặc dùng `Ctrl+F`/`Tab`/`Enter`."
        )
    return (
        f"(Lưu ý: màn hình chỉ đổi {diff_pct:.1f}% — kiểm tra xem đã chuyển trang thật chưa và xem tâm chữ thập ĐỎ trên lưới tọa độ.)"
    )
