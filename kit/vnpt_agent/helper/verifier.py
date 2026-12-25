"""Zero-history red-team verifier helpers for the VNPT Track 2 agent."""
from __future__ import annotations

import json
import re
from typing import Any

_X11_RE = re.compile(
    r"\bx11\b|x11_gui|xdotool|\bDISPLAY\b|:99\b|desktop\s+gui|"
    r"màn hình\s+x11|giao diện đồ họa|môi trường đồ họa",
    re.I,
)
_HTTP_GUI_RE = re.compile(
    r"gui\.local|gui_token|/app/\.gui_token|\bhttp_gui\b|/v1/action|"
    r"gui[_ -]?api|giao diện điều khiển qua http|bảng điều khiển qua http",
    re.I,
)
_BIZ_RE = re.compile(
    r"/app/\.session|(?:^|[\s,;|])session=|session=/app|biz_only|\bbiz\b|"
    r"web\s*/\s*api|\bweb\s*app\b|\bwebsite\b|trang web|ứng dụng web|"
    r"\bapi\b|https?://|localhost|hosts=(?!none\b)\S+|\bweb\b",
    re.I,
)

RED_TEAM_SYSTEM_PROMPT: str = """Bạn là RED-TEAM VERIFIER độc lập (QA đối kháng) cho một bài benchmark tự động.
Bạn CHỈ được đối chiếu: (1) đặc tả gốc của bài, (2) quy tắc/pinned facts, (3) output cuối cùng và bằng chứng thực thi được cung cấp. KHÔNG có lịch sử chat; không suy đoán, không bịa yêu cầu ngoài văn bản.
Nhiệm vụ: tìm lỗi chặn hoàn thành có thể CHỨNG MINH từ văn bản: thiếu yêu cầu/điều kiện vai trò, thiếu số lượng hoặc bỏ sót dòng/mục, sai định dạng bắt buộc, không khớp dữ liệu gốc, thiếu thao tác ghi thật đã xác minh khi đề yêu cầu thay đổi trạng thái, hoặc kết quả cuối không khớp đặc tả.
Chống suy đoán & không bịa kết quả: không chấp nhận việc tự điền giá trị suy đoán hoặc giả vờ hoàn tất cho trường/mục chưa xác minh hay chưa ghi thật khi dữ liệu thiếu hoặc sắp hết giờ; nếu bằng chứng (output/checklist/writes) cho thấy agent bịa kết quả hoặc che giấu mục chưa xác minh thay vì ghi rõ trạng thái thiếu kèm lý do cụ thể, hãy đánh dấu blocker khi chứng minh được trực tiếp.
Chỉ đánh dấu confidence="high" VÀ severity="blocker" khi có mâu thuẫn cụ thể, chứng minh được trực tiếp từ các phần được cung cấp. Nếu còn nghi ngờ, thiếu bằng chứng, thiếu quy tắc/bảng ánh xạ rõ ràng từ dữ liệu gốc, hoặc chỉ là lỗi phong cách/nhỏ không nằm trong đặc tả: dùng confidence "medium"/"low" hoặc severity "minor". TUYỆT ĐỐI không suy diễn thêm yêu cầu; không flag lỗi style vặt.
Trả về DUY NHẤT một JSON object hợp lệ (không markdown, không chữ thừa) đúng schema:
{"verdict":"PASS"|"FAIL","confidence":"high"|"medium"|"low","defects":[{"severity":"blocker"|"minor","category":"...","evidence":"...","fix_hint":"..."}]}
Gate: chỉ verdict="FAIL" + confidence="high" + ít nhất một defect severity="blocker" mới đủ chặn kết thúc. Nếu không chứng minh được blocker, trả verdict="PASS" hoặc FAIL không có blocker với confidence thấp hơn. defects rỗng nếu không có lỗi."""


def _clip(text: str, limit: int) -> str:
    """Return text clipped to at most ``limit`` characters."""
    return str(text or "")[: max(0, limit)]


def _head_tail(text: str, head: int, tail: int) -> str:
    s = str(text or "")
    if len(s) <= head + tail:
        return s
    return s[:head] + "\n…\n" + s[-tail:]


def detect_surface_type(surface_info: str, instruction: str) -> str:
    """Classify task surface into x11, http_gui, biz_only, or pure_cli."""
    info = str(surface_info or "")
    inst = str(instruction or "")
    if _X11_RE.search(info) or _X11_RE.search(inst):
        return "x11"
    if _HTTP_GUI_RE.search(info) or _HTTP_GUI_RE.search(inst):
        return "http_gui"
    if _BIZ_RE.search(info) or _BIZ_RE.search(inst):
        return "biz_only"
    return "pure_cli"


def should_run_red_team(
    *,
    finish_audit_bounces: int,
    remaining_sec: float,
    task_tokens: int,
    step_idx: int,
    max_steps: int,
    finalize_mode: bool,
    has_output_or_mutation: bool,
    t_step: float | None = None,
) -> bool:
    """Return True iff the one-shot red-team verifier is safe and useful to run."""
    min_rem = max(75.0, 3.0 * float(t_step)) if t_step is not None else 95.0
    return bool(
        not finalize_mode
        and finish_audit_bounces < 1
        and remaining_sec >= min_rem
        and task_tokens < 400_000
        and step_idx <= max_steps - 4
        and has_output_or_mutation
    )


def build_verifier_messages(
    *,
    instruction: str,
    surface_type: str,
    summary: str,
    output_preview: str,
    evidence: str,
    pinned_facts: str = "",
) -> list[dict[str, str]]:
    """Build zero-history [system, user] messages with bounded raw/evidence text."""
    pinned = _clip(pinned_facts, 2500) or "(không có)"
    user = (
        f"BỀ MẶT: {surface_type}\n\n"
        f"=== ĐẶC TẢ GỐC (raw task spec) ===\n{_clip(instruction, 3500)}\n\n"
        f"=== PINNED FACTS / QUY TẮC ===\n{pinned}\n\n"
        f"=== TÓM TẮT HÀNH ĐỘNG ===\n{_clip(summary, 800)}\n\n"
        f"=== OUTPUT CUỐI / PREVIEW ===\n{_head_tail(output_preview, 4000, 2000)}\n\n"
        f"=== BẰNG CHỨNG THỰC THI ===\n{_clip(evidence, 4000)}"
    )
    return [
        {"role": "system", "content": RED_TEAM_SYSTEM_PROMPT},
        {"role": "user", "content": user},
    ]


def _extract_json_obj(raw_text: str) -> dict[str, Any] | None:
    text = str(raw_text or "").strip()
    if not text:
        return None
    candidates = [text]
    fence = re.search(r"```(?:json)?\s*(.*?)```", text, re.S | re.I)
    if fence:
        candidates.insert(0, fence.group(1).strip())
    lo, hi = text.find("{"), text.rfind("}")
    if 0 <= lo < hi:
        candidates.append(text[lo : hi + 1])
    for cand in candidates:
        try:
            obj = json.loads(cand)
        except (ValueError, TypeError):
            continue
        if isinstance(obj, dict):
            return obj
    decoder = json.JSONDecoder()
    for idx, ch in enumerate(text):
        if ch != "{":
            continue
        try:
            obj, _ = decoder.raw_decode(text, idx)
        except ValueError:
            continue
        if isinstance(obj, dict):
            return obj
    return None


def parse_verifier_verdict(raw_text: str) -> tuple[bool, str, dict]:
    """Parse strict verdict JSON and apply the anti-false-positive bounce gate."""
    obj = _extract_json_obj(raw_text)
    if obj is None:
        return False, "Không parse được JSON verdict — fail-open, không chặn kết thúc.", {}

    verdict = str(obj.get("verdict") or "").strip().upper()
    confidence = str(obj.get("confidence") or "").strip().lower()
    defects = obj.get("defects")
    if not isinstance(defects, list):
        defects = []
    blockers = [
        d
        for d in defects
        if isinstance(d, dict) and str(d.get("severity") or "").strip().lower() == "blocker"
    ]
    should_bounce = verdict == "FAIL" and confidence == "high" and bool(blockers)
    if not should_bounce:
        if verdict == "PASS":
            note = "PASS — không cần bounce."
        elif verdict == "FAIL" and confidence == "high":
            note = "FAIL+high nhưng không có defect blocker — không bounce."
        elif verdict == "FAIL":
            note = f"FAIL nhưng confidence={confidence or 'không rõ'} — không đủ căn cứ bounce."
        else:
            note = "Verdict không ở trạng thái chặn — không bounce."
        return False, note, obj

    lines: list[str] = []
    for d in blockers:
        ev = str(d.get("evidence") or "").strip() or "(không nêu bằng chứng)"
        fx = str(d.get("fix_hint") or "").strip() or "(không nêu cách sửa)"
        lines.append(f"- Bằng chứng: {ev}\n  Cách sửa: {fx}")
    msg = "BLOCKER CẦN SỬA TRƯỚC KHI KẾT THÚC:\n" + "\n".join(lines)
    return True, msg, obj
