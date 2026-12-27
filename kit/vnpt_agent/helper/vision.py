"""Parallel vision/OCR extraction helper decoupled from VNPTBuilderAgent."""
from __future__ import annotations

import asyncio
import hashlib
import json
import random
import re
import shlex
import time
import uuid
from typing import Any

from harbor.environments.base import BaseEnvironment
from openai import APIStatusError, AsyncOpenAI, InternalServerError, RateLimitError

from .config import RATE_LIMIT_BACKOFF_SEC
from .controller import is_uncertain_ocr
from .probe import _safe_int
from .workspace import WorkspaceIndex


def _rate_limit_delay_sec(attempt: int) -> float:
    return min(
        62.0,
        max(
            RATE_LIMIT_BACKOFF_SEC[min(attempt, len(RATE_LIMIT_BACKOFF_SEC) - 1)],
            61.0 - (time.time() % 60.0),
        ),
    ) + random.uniform(0.25, 1.0)


_OCR_PREAMBLE_RE = re.compile(
    r"^(?:"
    r"chào bạn\b[^.\n]{0,60}(?:hình ảnh|ảnh (?:bạn )?cung cấp)|"
    r"(?:dưới|sau) đây là nội dung trích xuất từ (?:hình ảnh|ảnh)|"
    r"(?:here is the|below is the) (?:extracted|transcribed) text (?:from|in) (?:the )?(?:image|picture)"
    r")\b.*$",
    re.IGNORECASE,
)
_OCR_OUTRO_RE = re.compile(
    r"^(?=.*(?:hình ảnh|ảnh|văn bản vừa trích xuất|nội dung trích xuất|ocr|this image|the image|transcription|transcribed text|extracted text))"
    r"(?=.*(?:tôi có thể|mình có thể|hãy cho tôi biết|cứ cho tôi biết|đừng ngần ngại|let me know|would you like|i can|feel free|please ask)).*$",
    re.IGNORECASE,
)
_MARKDOWN_FENCE_RE = re.compile(r"^```(?:[A-Za-z0-9_-]+)?$")
_PACKED_DOC_MARKER_RE = re.compile(r"<<<VNPT_DOC_(\d+)>>>")


def _is_ocr_meta_line(line: str, pattern: re.Pattern[str]) -> bool:
    candidate = line.strip()
    candidate = re.sub(r"^\*\*(.+?)\*\*:?\s*$", r"\1", candidate)
    return bool(pattern.match(candidate))


def _is_markdown_fence(line: str) -> bool:
    return bool(_MARKDOWN_FENCE_RE.fullmatch(line.strip()))


def strip_ocr_chatter(text: str) -> str:
    """Remove clear OCR-response preambles/outros without changing document content."""
    original = text.strip()
    lines = text.splitlines(keepends=True)

    def line_text(index: int) -> str:
        return lines[index].rstrip("\r\n")

    start = 0
    end = len(lines)
    while start < end and not line_text(start).strip():
        start += 1
    while start < end:
        if (
            _is_markdown_fence(line_text(start))
            and start + 1 < end
            and _is_ocr_meta_line(line_text(start + 1), _OCR_PREAMBLE_RE)
        ):
            start += 1
        if not _is_ocr_meta_line(line_text(start), _OCR_PREAMBLE_RE):
            break
        start += 1
        if start < end and _is_markdown_fence(line_text(start)):
            start += 1
        while start < end and not line_text(start).strip():
            start += 1

    while end > start and not line_text(end - 1).strip():
        end -= 1
    while end > start:
        if (
            _is_markdown_fence(line_text(end - 1))
            and end - 2 >= start
            and _is_ocr_meta_line(line_text(end - 2), _OCR_OUTRO_RE)
        ):
            end -= 1
        if not _is_ocr_meta_line(line_text(end - 1), _OCR_OUTRO_RE):
            break
        end -= 1
        if end > start and _is_markdown_fence(line_text(end - 1)):
            end -= 1
        while end > start and not line_text(end - 1).strip():
            end -= 1

    return "".join(lines[start:end]).strip() or original


def _parse_packed_ocr_response(text: str, count: int) -> list[str | None]:
    """Extract OCR text by exact document markers; missing or duplicate markers stay unset."""
    matches = list(_PACKED_DOC_MARKER_RE.finditer(text))
    occurrences: dict[int, list[re.Match[str]]] = {}
    for match in matches:
        doc_index = int(match.group(1))
        if 0 <= doc_index < count:
            occurrences.setdefault(doc_index, []).append(match)

    parsed: list[str | None] = [None] * count
    for doc_index, doc_matches in occurrences.items():
        if len(doc_matches) != 1:
            continue
        marker = doc_matches[0]
        next_matches = [match for match in matches if match.start() > marker.start()]
        end = next_matches[0].start() if next_matches else len(text)
        segment = strip_ocr_chatter(text[marker.end():end])
        if segment:
            parsed[doc_index] = segment
    return parsed


def _merge_ocr_index(
    index: dict[str, Any],
    source_path: str,
    page: int | None,
    ocr_path: str,
    label: str,
    kind: str,
    tier: str,
    chars: int,
) -> dict[str, Any]:
    """Merge one OCR artifact into the provenance index, preferring pro results."""
    by_source = index.setdefault("by_source", {})
    by_ocr_path = index.setdefault("by_ocr_path", {})
    record = {
        "source_path": source_path,
        "page": page,
        "label": label,
        "kind": kind,
        "tier": tier,
        "chars": chars,
    }
    prior = by_ocr_path.get(ocr_path)
    if prior and prior.get("tier", "").startswith("v-pro") and not tier.startswith("v-pro"):
        record = prior
    by_ocr_path[ocr_path] = record
    source_records = by_source.setdefault(source_path, [])
    source_records[:] = [entry for entry in source_records if entry.get("ocr_path") != ocr_path]
    source_records.append({"page": record["page"], "ocr_path": ocr_path, "label": record["label"],
                           "kind": record["kind"], "tier": record["tier"], "chars": record["chars"]})
    return index


async def extract_vision_batch(
    agent: Any,
    env: BaseEnvironment,
    client: AsyncOpenAI,
    models: dict[str, str],
    args: dict[str, Any],
    *,
    remaining_sec: float,
    vision_cache: dict[tuple[str, int, int, bool, str], tuple[str, str]],
    ws_index: WorkspaceIndex | None = None,
    ocr_file_index: dict[tuple[str, int, int], tuple[bool, str, str]] | None = None,
    reocr_counts: dict[tuple[str, int, int], int] | None = None,
    read_file_cache: dict[tuple[Any, ...], tuple[int, str, bool]] | None = None,
) -> tuple[str, bool, int, int]:
    """Batch parallel OCR/vision extraction with adaptive DPI, anti-diacritic-hallucination prompt, and caching."""
    raw_paths = args.get("paths")
    paths = list(dict.fromkeys(p.strip() for p in raw_paths if isinstance(p, str) and p.strip())) if isinstance(raw_paths, list) else []
    if not paths:
        return "Lỗi `extract_vision`: danh sách `paths` rỗng.", False, 0, 0
    prompt_extra = str(args.get("prompt") or "").strip()
    p_start = max(1, _safe_int(args.get("page_start"), 1))
    p_end = max(p_start, _safe_int(args.get("page_end"), p_start + 7))
    high_precision = bool(args.get("high_precision", False))
    force_reocr = bool(args.get("force_reocr", False))
    prompt_hash = hashlib.sha1(prompt_extra.encode("utf-8", "ignore")).hexdigest()[:8] if prompt_extra else "default"
    max_items = 8 if high_precision else 12
    pdf_dpi = 200 if high_precision else 160
    pdf_fmt_flag = "-png" if high_precision else "-jpeg"
    pdf_glob_ext = ".png" if high_precision else ".jpg"

    stat_py = (
        "import json, os\n"
        f"paths = json.loads({json.dumps(paths, ensure_ascii=False)!r})\n"
        "res = {}\n"
        "for p in paths:\n"
        "  if os.path.isfile(p):\n"
        "    st = os.stat(p)\n"
        "    res[p] = [int(st.st_size), int(st.st_mtime)]\n"
        "print(json.dumps(res))\n"
    )
    src_stats: dict[str, tuple[int, int]] = {}
    rc_st, out_st, _ = await agent._exec(env, f"python3 -c {shlex.quote(stat_py)}", timeout_sec=10)
    if rc_st == 0 and out_st.strip():
        try:
            parsed = json.loads(out_st.strip().splitlines()[-1])
            if isinstance(parsed, dict):
                for k, v in parsed.items():
                    if isinstance(v, list) and len(v) == 2:
                        src_stats[k] = (int(v[0]), int(v[1]))
        except ValueError:
            pass

    items: list[tuple[str, str, tuple[str, int, int, bool, str]]] = []
    text_blocks: list[str] = []
    errors: list[str] = []
    skipped_paths: list[str] = []
    coverage: list[dict[str, Any]] = []
    capped_note = ""
    remaining_pdf_ranges: list[str] = []

    def add_coverage(path: str, status: str, *, page: int | None = None, reason: str = "") -> None:
        entry: dict[str, Any] = {"path": path, "status": status}
        if page is not None:
            entry["page"] = page
        if reason:
            entry["reason"] = reason
        coverage.append(entry)

    def coverage_warning() -> str:
        missing = [entry for entry in coverage if entry["status"] != "ok"]
        if not missing:
            return ""
        return "[OCR COVERAGE INCOMPLETE] " + json.dumps(missing, ensure_ascii=False, separators=(",", ":"))

    for idx_p, p in enumerate(paths):
        if len(items) >= max_items:
            skipped_paths.extend(paths[idx_p:])
            for skipped in paths[idx_p:]:
                add_coverage(skipped, "skipped", reason="item_limit")
            break
        if p not in src_stats:
            errors.append(f"=== {p} ===\n(Không tìm thấy tệp `{p}` trong container.)")
            add_coverage(p, "failed", reason="error:file_not_found")
            continue
        sz, mtime = src_stats[p]
        if p.lower().endswith(".pdf"):
            rem_slots = max_items - len(items)
            requested_end = p_end
            rc_inf, out_inf, _ = await agent._exec(
                env,
                f"pdfinfo {shlex.quote(p)} 2>/dev/null | awk '/^Pages:/{{print $2}}' || true",
                timeout_sec=8,
            )
            if rc_inf == 0 and (out_inf or "").strip().isdigit():
                total_pg = int(out_inf.strip())
                if total_pg > 0:
                    if p_start > total_pg:
                        add_coverage(p, "skipped", reason=f"page_start>{total_pg}")
                        continue
                    requested_end = min(requested_end, total_pg)
            limit_end = min(requested_end, p_start + rem_slots - 1)
            eff_end = limit_end
            if limit_end < requested_end:
                for skipped_pg in range(limit_end + 1, requested_end + 1):
                    add_coverage(p, "skipped", page=skipped_pg, reason="item_limit")
            scan_pages: list[int] = []
            page_numbers = list(range(p_start, eff_end + 1))
            page_text_py = (
                "import json, subprocess\n"
                f"p = {json.dumps(p, ensure_ascii=False)!r}\n"
                f"pages = {page_numbers!r}\n"
                "res = {}\n"
                "for pg in pages:\n"
                "  cp = subprocess.run(['pdftotext','-layout','-f',str(pg),'-l',str(pg),p,'-'], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)\n"
                "  res[str(pg)] = {'rc': cp.returncode, 'text': cp.stdout.decode('utf-8','replace')}\n"
                "print(json.dumps(res, ensure_ascii=False))\n"
            )
            rc_txt, out_txt, _ = await agent._exec(
                env,
                f"python3 -c {shlex.quote(page_text_py)}",
                timeout_sec=15,
            )
            pdf_page_texts: dict[str, dict[str, Any]] = {}
            if rc_txt == 0 and out_txt.strip():
                try:
                    parsed_pages = json.loads(out_txt.strip().splitlines()[-1])
                    if isinstance(parsed_pages, dict):
                        pdf_page_texts = parsed_pages
                except ValueError:
                    pass
            for pg_num in page_numbers:
                page_result = pdf_page_texts.get(str(pg_num), {})
                clean_txt = str(page_result.get("text", "") or "").strip()
                page_rc = int(page_result.get("rc", 1) or 0)
                if page_rc == 0 and len("".join(clean_txt.split())) >= 100 and clean_txt.count("\ufffd") <= 3:
                    text_blocks.append(f"=== {p} (trang {pg_num}, pdftotext) ===\n{clean_txt}")
                    add_coverage(p, "ok", page=pg_num, reason="pdftotext")
                else:
                    scan_pages.append(pg_num)
            if eff_end < requested_end and not scan_pages:
                remaining_pdf_ranges.append(f"{p}: trang {eff_end + 1}..{requested_end}")
                capped_note = f"\n(Đã giới hạn tới trang {eff_end} mỗi lượt — gọi thêm `extract_vision(paths=[{p!r}], page_start={eff_end + 1}, page_end={requested_end})` để đọc tiếp trang {eff_end + 1}..{requested_end}.)"
            if not scan_pages:
                continue
            ocr_dir = f"/tmp/vnpt_pdf_{uuid.uuid4().hex[:8]}"
            prefix = f"{ocr_dir}/p"
            rc_pdf, out_pdf, err_pdf = await agent._exec(
                env,
                f"if mkdir -p {ocr_dir}; then pdftoppm {pdf_fmt_flag} -r {pdf_dpi} -f {min(scan_pages)} -l {max(scan_pages)} {shlex.quote(p)} {prefix}; _rc=$?; else _rc=$?; fi; ls -1 {prefix}*{pdf_glob_ext} 2>/dev/null; exit $_rc",
                timeout_sec=35 if high_precision else 30,
            )
            imgs = sorted(ln.strip() for ln in out_pdf.splitlines() if ln.strip().endswith((".png", ".jpg", ".jpeg")))
            if not imgs:
                errors.append(f"=== {p} ===\n(Lỗi chuyển PDF sang ảnh rc={rc_pdf}: {(err_pdf or out_pdf)[:200]})")
                for pg_num in scan_pages:
                    add_coverage(p, "failed", page=pg_num, reason=f"error:pdftoppm_rc_{rc_pdf}")
                continue
            page_images: dict[int, str] = {}
            for img_p in imgs:
                match = re.search(r"-(\d+)\.(?:png|jpe?g)$", img_p, re.IGNORECASE)
                if match:
                    page_images[int(match.group(1))] = img_p
            for pg_num in scan_pages:
                img_p = page_images.get(pg_num)
                if img_p is None:
                    add_coverage(p, "failed", page=pg_num, reason=f"error:page_image_missing_rc_{rc_pdf}")
                    continue
                if len(items) >= max_items:
                    skipped_paths.append(f"{p}#p{pg_num}")
                    add_coverage(p, "skipped", page=pg_num, reason="item_limit")
                    remaining_pdf_ranges.append(f"{p}: trang {pg_num}..{requested_end}")
                    break
                label = f"{p} (trang {pg_num})"
                items.append((label, img_p, (f"{p}#p{pg_num}", sz, mtime, high_precision, prompt_hash)))
            if eff_end < requested_end:
                remaining_pdf_ranges.append(f"{p}: trang {eff_end + 1}..{requested_end}")
                capped_note = f"\n(Đã giới hạn tối đa {max_items} ảnh/trang mỗi lượt — gọi thêm `extract_vision(paths=[{p!r}], page_start={eff_end + 1}, page_end={requested_end})` để đọc tiếp trang {eff_end + 1}..{requested_end}.)"
        else:
            items.append((p, p, (p, sz, mtime, high_precision, prompt_hash)))
    if skipped_paths:
        remaining_files = [p for p in skipped_paths if "#p" not in p]
        if remaining_files:
            preview = ", ".join(remaining_files)
            capped_note += f"\n(CHƯA xử lý các tệp còn lại: {preview} — gọi thêm `extract_vision(paths=[{', '.join(repr(p) for p in remaining_files)}])`.)"
    if remaining_pdf_ranges:
        unique_ranges = list(dict.fromkeys(remaining_pdf_ranges))
        capped_note += "\n(CHƯA xử lý phần PDF còn lại: " + "; ".join(unique_ranges) + " — gọi `extract_vision` với đúng `page_start`/`page_end` tương ứng.)"
    if high_precision and any(path.lower().endswith(".pdf") for path in paths) and len(items) >= 4:
        capped_note += "\n(Lô PDF in sạch xử lý nhanh hơn và tránh 429 với `high_precision=False`.)"

    if not items:
        warning = coverage_warning()
        if text_blocks:
            result = "\n\n".join(text_blocks + errors) + capped_note
            return result + ("\n\n" + warning if warning else ""), True, 0, 0
        result = "\n\n".join(errors) or "Không có ảnh hợp lệ để trích xuất."
        return result + ("\n\n" + warning if warning else ""), False, 0, 0

    vision_model = models["pro"] if high_precision else models["swift"]
    base_prompt = (
        "KHÔNG chào hỏi, mở đầu, kết luận hay giải thích; bắt đầu ngay bằng nội dung tài liệu. "
        "Trình bày trường khóa-giá trị theo dạng Nhãn: Giá trị, không bọc nhãn hoặc giá trị bằng `**`; giữ bảng ở dạng Markdown chuẩn. "
        "Trích xuất NGUYÊN VĂN toàn bộ chữ tiếng Việt (giữ CHÍNH XÁC từng ký tự, dấu thanh trên tên riêng/họ tên/địa danh, mã hiệu, ngày tháng, con số, đơn vị tiền tệ). "
        "QUAN TRỌNG: Đọc theo đúng hình nét trên ảnh — KHÔNG tự sửa dấu thanh hoặc chuẩn hóa tên riêng ít gặp sang từ/tên phổ biến hơn; "
        "nếu chữ hoặc dấu thanh nhỏ khó phân biệt (ví dụ ngang vs huyền/hỏi/ngã/nặng), đánh dấu `[nghi ngờ dấu]` hoặc `[mờ]` thay vì đoán. "
        "Đối chiếu số tiền với số viết bằng chữ nếu có, soi kỹ các chữ số/chữ viết tay dễ nhầm (0/2/3/8, 1/7, 3/9, o/a/c và dấu thanh tiếng Việt) mà không đoán. "
        "Trong ô bảng, đọc kỹ dấu ✓/✗ mờ theo từng hàng/cột và ghi rõ `có`/`không` hoặc `✓`/`✗`; nếu chữ xoay ngược 180° không đọc được, đánh dấu `[xoay]` thay vì đoán."
    )
    if prompt_extra:
        base_prompt += f"\nYêu cầu trọng tâm:\n{prompt_extra}"

    sem = asyncio.Semaphore(2 if high_precision else 3)
    t_vis_start = time.monotonic()

    def _cached_result(
        label: str,
        ckey: tuple[str, int, int, bool, str],
    ) -> tuple[str, int, int, bool, str, str] | None:
        if force_reocr:
            return None
        tier_tag = "v-pro" if ckey[3] else "v-swift"
        f_key = (ckey[0], ckey[1], ckey[2])
        if ckey in vision_cache:
            cached_txt, saved_p = vision_cache[ckey]
            preview = cached_txt[:1200] + ("\n…[đã rút gọn — xem toàn văn tại tệp bên trên]" if len(cached_txt) > 1200 else "")
            return (
                f"=== {label} (ĐÃ OCR bằng {tier_tag}, lưu tại {saved_p} — dùng exec_python/read_file tra cứu, KHÔNG OCR lặp) ===\n{preview}",
                0,
                0,
                True,
                "ok",
                "cache",
            )
        prev_any = ocr_file_index.get(f_key) if ocr_file_index is not None else None
        if prev_any is not None and prev_any[0]:
            cached_txt, saved_p = prev_any[1], prev_any[2]
            preview = cached_txt[:1200] + ("\n…[đã rút gọn — xem toàn văn tại tệp bên trên]" if len(cached_txt) > 1200 else "")
            return (
                f"=== {label} (ĐÃ OCR v-pro trước đó với prompt khác, lưu tại {saved_p} — KHÔNG OCR lặp; đọc tệp bằng exec_python/read_file) ===\n{preview}",
                0,
                0,
                True,
                "ok",
                "cache",
            )
        return None

    async def _store_ocr_result(
        label: str,
        ckey: tuple[str, int, int, bool, str],
        content: str,
        pt: int,
        ct: int,
        used_is_pro: bool,
        used_tier: str,
    ) -> tuple[str, int, int, bool, str, str]:
        f_key = (ckey[0], ckey[1], ckey[2])
        ocr_id = hashlib.sha1(f"{ckey[0]}|{ckey[1]}|{ckey[2]}|{ckey[3]}|{ckey[4]}".encode("utf-8", "ignore")).hexdigest()[:12]
        saved_p = f"/tmp/work/ocr/{ocr_id}.txt"
        try:
            await agent._upload_text(env, saved_p, content)
        except Exception:
            saved_p = ""
        vision_cache[ckey] = (content, saved_p or "(chưa lưu)")
        if ocr_file_index is not None:
            prev_e = ocr_file_index.get(f_key)
            if prev_e is None or used_is_pro or not prev_e[0]:
                ocr_file_index[f_key] = (used_is_pro, content, saved_p or "(chưa lưu)")
        if force_reocr and reocr_counts is not None:
            reocr_counts[f_key] = reocr_counts.get(f_key, 0) + 1
        if force_reocr and read_file_cache is not None and saved_p:
            for _rk in [k for k in read_file_cache if k and k[0] == saved_p]:
                read_file_cache.pop(_rk, None)
        if ws_index is not None and saved_p:
            ws_index.record_ocr_file(ckey[0], saved_p)
        save_note = f" [toàn văn đã lưu tại {saved_p} — tra cứu bằng `vnpt_kit.ocr_index()` hoặc exec_python/read_file, KHÔNG OCR lặp]" if saved_p else ""
        return f"=== {label} ({used_tier}){save_note} ===\n{content}", pt, ct, True, "ok", ""

    async def _ocr_one(
        label: str,
        img_path: str,
        ckey: tuple[str, int, int, bool, str],
        *,
        model_override: str | None = None,
    ) -> tuple[str, int, int, bool, str, str]:
        f_key = (ckey[0], ckey[1], ckey[2])
        prev_any = ocr_file_index.get(f_key) if ocr_file_index is not None else None
        cached = _cached_result(label, ckey)
        if cached is not None:
            return cached
        if force_reocr and prev_any is not None and prev_any[0]:
            prev_txt, saved_p = prev_any[1], prev_any[2]
            prev_reocr = reocr_counts.get(f_key, 0) if reocr_counts is not None else 0
            batch_reocr_too_broad = len(paths) > 1 or remaining_sec < 240.0
            is_clean_full = len(prev_txt.strip()) >= 120 and "[mờ]" not in prev_txt.lower() and "[nghi ngờ dấu]" not in prev_txt.lower()
            if prev_reocr >= 1 or (is_clean_full and batch_reocr_too_broad):
                preview = prev_txt[:1500] + ("\n…[đã rút gọn — xem toàn văn tại tệp bên trên]" if len(prev_txt) > 1500 else "")
                if prev_reocr >= 1:
                    reason = "đã đạt giới hạn re-OCR (1 lần/ảnh)"
                elif len(paths) > 1:
                    reason = "chỉ cho phép force_reocr=True từng ảnh đơn lẻ khi nghi sai số/dấu, không re-OCR cả lô"
                else:
                    reason = "không đủ thời gian (<240s) để re-OCR ảnh đã có bản v-pro"
                return (
                    f"=== {label} (CHẶN RE-OCR LẶP: {reason}; dùng bản lưu tại {saved_p}) ===\n{preview}",
                    0,
                    0,
                    True,
                    "ok",
                    "cache",
                )
        async with sem:
            use_high_res = high_precision or bool(model_override and "pro" in model_override.lower())
            data_url, info = await agent._read_image_data_url(env, img_path, max_dim=1800 if use_high_res else 1400)
            if not data_url:
                return f"=== {label} ===\n(Lỗi đọc ảnh: {info})", 0, 0, False, "failed", "error:image_read"
            candidates = [model_override or vision_model]
            if model_override is None and models.get("swift") and models["swift"] != vision_model:
                candidates.append(models["swift"])
            last_err = ""
            saw_rate_limited = False
            for cand_m in candidates:
                kwargs: dict[str, Any] = {
                    "model": cand_m,
                    "messages": [
                        {
                            "role": "user",
                            "content": [
                                {"type": "text", "text": base_prompt},
                                {"type": "image_url", "image_url": {"url": data_url}},
                            ],
                        }
                    ],
                    "temperature": 0,
                    "stream": False,
                    "max_tokens": 3072,
                }
                if "pro" not in cand_m.lower():
                    kwargs["extra_body"] = {"chat_template_kwargs": {"enable_thinking": False}}
                for att_v in range(3):
                    rem_try = max(5.0, remaining_sec - (time.monotonic() - t_vis_start))
                    try:
                        resp = await asyncio.wait_for(
                            client.chat.completions.create(**kwargs),
                            timeout=min(40.0 if "pro" in cand_m.lower() else 30.0, rem_try),
                        )
                        content = strip_ocr_chatter((resp.choices[0].message.content or "").strip()) or "(Trống)"
                        usage = getattr(resp, "usage", None)
                        pt = int(getattr(usage, "prompt_tokens", 0) or 0)
                        ct = int(getattr(usage, "completion_tokens", 0) or 0)
                        used_is_pro = "pro" in cand_m.lower()
                        used_tier = "v-pro" if used_is_pro else "v-swift"
                        if (
                            not used_is_pro
                            and models.get("pro")
                            and models["pro"] != cand_m
                            and is_uncertain_ocr(content)
                            and (remaining_sec - (time.monotonic() - t_vis_start)) > 15.0
                        ):
                            try:
                                hi_url, _ = await agent._read_image_data_url(env, img_path, max_dim=1800)
                                esc_url = hi_url or data_url
                                esc_kwargs = {
                                    "model": models["pro"],
                                    "messages": [
                                        {
                                            "role": "user",
                                            "content": [
                                                {"type": "text", "text": base_prompt},
                                                {"type": "image_url", "image_url": {"url": esc_url}},
                                            ],
                                        }
                                    ],
                                    "temperature": 0,
                                    "stream": False,
                                    "max_tokens": 3072,
                                }
                                esc_rem = max(5.0, remaining_sec - (time.monotonic() - t_vis_start))
                                esc_resp = await asyncio.wait_for(
                                    client.chat.completions.create(**esc_kwargs),
                                    timeout=min(40.0, esc_rem),
                                )
                                esc_txt = strip_ocr_chatter((esc_resp.choices[0].message.content or "").strip())
                                esc_usage = getattr(esc_resp, "usage", None)
                                pt += int(getattr(esc_usage, "prompt_tokens", 0) or 0)
                                ct += int(getattr(esc_usage, "completion_tokens", 0) or 0)
                                if esc_txt and esc_txt != "(Trống)":
                                    content = esc_txt
                                    used_is_pro = True
                                    used_tier = "v-pro (auto)"
                            except Exception as esc_exc:
                                esc_rl = (
                                    isinstance(esc_exc, RateLimitError)
                                    or (isinstance(esc_exc, APIStatusError) and esc_exc.status_code == 429)
                                    or "429" in str(esc_exc)
                                )
                                esc_tag = "rate_limited:429" if esc_rl else type(esc_exc).__name__
                                used_tier = f"{used_tier} [pro-esc:{esc_tag}]"
                        return await _store_ocr_result(label, ckey, content, pt, ct, used_is_pro, used_tier)
                    except Exception as exc:
                        last_err = f"{type(exc).__name__}: {exc}"
                        is_rl = (
                            isinstance(exc, RateLimitError)
                            or (isinstance(exc, APIStatusError) and exc.status_code == 429)
                            or "429" in last_err
                        )
                        if is_rl:
                            saw_rate_limited = True
                            if att_v < 2:
                                delay = _rate_limit_delay_sec(att_v)
                                if rem_try >= delay + 30.0:
                                    await asyncio.sleep(delay)
                                    continue
                            break
                        is_5xx = isinstance(exc, InternalServerError) or (
                            isinstance(exc, APIStatusError) and exc.status_code in (500, 502, 503, 504)
                        )
                        if is_5xx and att_v < 2 and rem_try >= 45.0:
                            await asyncio.sleep(RATE_LIMIT_BACKOFF_SEC[min(att_v, len(RATE_LIMIT_BACKOFF_SEC) - 1)] + random.uniform(0.25, 1.0))
                            continue
                        break
            reason = "rate_limited:429" if last_err and saw_rate_limited else (
                "timeout" if "TimeoutError" in last_err or "timed out" in last_err.lower() else "error:vision"
            )
            return f"=== {label} ===\n(Lỗi trích xuất vision: {last_err})", 0, 0, False, "rate_limited" if saw_rate_limited else "failed", reason

    async def _ocr_packed_chunk(
        chunk: list[tuple[str, str, tuple[str, int, int, bool, str]]],
    ) -> list[tuple[str, int, int, bool, str, str]]:
        async with sem:
            reads = await asyncio.gather(
                *(agent._read_image_data_url(env, img_path, max_dim=1800 if high_precision else 1400) for _, img_path, _ in chunk),
                return_exceptions=True,
            )
            valid: list[tuple[int, tuple[str, str, tuple[str, int, int, bool, str]], str]] = []
            results_by_index: dict[int, tuple[str, int, int, bool, str, str]] = {}
            for chunk_index, (item, read_result) in enumerate(zip(chunk, reads)):
                label = item[0]
                if isinstance(read_result, BaseException):
                    if not isinstance(read_result, Exception):
                        raise read_result
                    results_by_index[chunk_index] = (
                        f"=== {label} ===\n(Lỗi đọc ảnh: {read_result})", 0, 0, False, "failed", "error:image_read"
                    )
                    continue
                data_url, _info = read_result
                if data_url:
                    valid.append((chunk_index, item, data_url))
                else:
                    results_by_index[chunk_index] = (
                        f"=== {label} ===\n(Lỗi đọc ảnh: {_info})", 0, 0, False, "failed", "error:image_read"
                    )

            parsed: list[str | None] | None = None
            pt = ct = 0
            rate_limited_error = ""
            if len(valid) >= 2:
                pack_prompt = (
                    f"{base_prompt}\n\n"
                    "Có nhiều ảnh đính kèm theo thứ tự. Trích xuất riêng từng ảnh theo ánh xạ sau:\n"
                    + "\n".join(f"Ảnh {i + 1}: <<<VNPT_DOC_{i}>>>" for i in range(len(valid)))
                    + "\nChỉ xuất nội dung theo thứ tự; mỗi nội dung bắt đầu bằng marker tương ứng trên một dòng riêng."
                    + "\nKhông viết lời chào, giải thích hoặc nội dung nào trước marker đầu tiên hay sau tài liệu cuối."
                )
                packed_content: list[dict[str, Any]] = [{"type": "text", "text": pack_prompt}]
                packed_content.extend(
                    {"type": "image_url", "image_url": {"url": data_url}}
                    for _, _, data_url in valid
                )
                kwargs: dict[str, Any] = {
                    "model": vision_model,
                    "messages": [{"role": "user", "content": packed_content}],
                    "temperature": 0,
                    "stream": False,
                    "max_tokens": min(8192, 2048 * len(valid)),
                }
                if "pro" not in vision_model.lower():
                    kwargs["extra_body"] = {"chat_template_kwargs": {"enable_thinking": False}}
                for pack_attempt in range(2):
                    rem_try = max(5.0, remaining_sec - (time.monotonic() - t_vis_start))
                    try:
                        resp = await asyncio.wait_for(
                            client.chat.completions.create(**kwargs),
                            timeout=min(45.0 if "pro" in vision_model.lower() else 35.0, rem_try),
                        )
                        raw_content = resp.choices[0].message.content or ""
                        parsed = _parse_packed_ocr_response(raw_content, len(valid))
                        usage = getattr(resp, "usage", None)
                        pt = int(getattr(usage, "prompt_tokens", 0) or 0)
                        ct = int(getattr(usage, "completion_tokens", 0) or 0)
                        rate_limited_error = ""
                        break
                    except Exception as exc:
                        is_rl = (
                            isinstance(exc, RateLimitError)
                            or (isinstance(exc, APIStatusError) and exc.status_code == 429)
                            or "429" in str(exc)
                        )
                        if not is_rl:
                            parsed = None
                            rate_limited_error = ""
                            break
                        rate_limited_error = f"{type(exc).__name__}: {exc}"
                        if pack_attempt == 0:
                            delay = _rate_limit_delay_sec(pack_attempt)
                            if rem_try >= delay + 30.0:
                                await asyncio.sleep(delay)
                                continue
                        break

        fallback_indices: list[int] = []
        token_shares: dict[int, tuple[int, int]] = {}
        if rate_limited_error:
            for chunk_index, (label, _img_path, _ckey), _data_url in valid:
                results_by_index[chunk_index] = (
                    f"=== {label} ===\n(Lỗi trích xuất vision: {rate_limited_error})",
                    0,
                    0,
                    False,
                    "rate_limited",
                    "rate_limited:429",
                )
            return [results_by_index[i] for i in range(len(chunk))]

        if parsed is not None:
            pt_each, pt_extra = divmod(pt, len(valid))
            ct_each, ct_extra = divmod(ct, len(valid))
            for valid_index, (chunk_index, (label, _img_path, ckey), _data_url) in enumerate(valid):
                item_pt = pt_each + (1 if valid_index < pt_extra else 0)
                item_ct = ct_each + (1 if valid_index < ct_extra else 0)
                content = parsed[valid_index]
                if content is None:
                    fallback_indices.append(chunk_index)
                    token_shares[chunk_index] = (item_pt, item_ct)
                    continue
                used_is_pro = "pro" in vision_model.lower()
                if (
                    not used_is_pro
                    and models.get("pro")
                    and ("[mờ]" in content.lower() or "[nghi ngờ dấu]" in content.lower())
                    and (remaining_sec - (time.monotonic() - t_vis_start)) > 15.0
                ):
                    pro_result = await _ocr_one(label, _img_path, ckey, model_override=models["pro"])
                    if pro_result[3]:
                        results_by_index[chunk_index] = (
                            pro_result[0],
                            pro_result[1] + item_pt,
                            pro_result[2] + item_ct,
                            *pro_result[3:],
                        )
                        continue
                used_tier = "v-pro" if used_is_pro else "v-swift"
                results_by_index[chunk_index] = await _store_ocr_result(
                    label, ckey, content, item_pt, item_ct, used_is_pro, used_tier
                )
        else:
            fallback_indices = [chunk_index for chunk_index, _item, _data_url in valid]

        fallback_results = await asyncio.gather(
            *(
                _ocr_one(chunk[i][0], chunk[i][1], chunk[i][2])
                for i in fallback_indices
            )
        )
        for chunk_index, result in zip(fallback_indices, fallback_results):
            extra_pt, extra_ct = token_shares.get(chunk_index, (0, 0))
            if extra_pt or extra_ct:
                result = (result[0], result[1] + extra_pt, result[2] + extra_ct, *result[3:])
            results_by_index[chunk_index] = result
        return [results_by_index[i] for i in range(len(chunk))]

    if force_reocr:
        results = await asyncio.gather(*(_ocr_one(lbl, ip, ck) for lbl, ip, ck in items))
    else:
        results_by_item: list[tuple[str, int, int, bool, str, str] | None] = [None] * len(items)
        pending_indices: list[int] = []
        for item_index, (label, _img_path, ckey) in enumerate(items):
            cached_result = _cached_result(label, ckey)
            if cached_result is None:
                pending_indices.append(item_index)
            else:
                results_by_item[item_index] = cached_result

        pack_size = 2 if high_precision else 4
        chunks = [pending_indices[i:i + pack_size] for i in range(0, len(pending_indices), pack_size)]

        async def _run_chunk(indices: list[int]) -> list[tuple[int, tuple[str, int, int, bool, str, str]]]:
            chunk = [items[i] for i in indices]
            if len(chunk) == 1:
                label, img_path, ckey = chunk[0]
                return [(indices[0], await _ocr_one(label, img_path, ckey))]
            chunk_results = await _ocr_packed_chunk(chunk)
            return list(zip(indices, chunk_results))

        chunk_results = await asyncio.gather(*(_run_chunk(chunk) for chunk in chunks))
        for results_in_chunk in chunk_results:
            for item_index, result in results_in_chunk:
                results_by_item[item_index] = result
        results = []
        for result in results_by_item:
            if result is None:
                raise RuntimeError("OCR batch omitted a result for an input item.")
            results.append(result)

    blocks = list(text_blocks) + list(errors)
    total_pt = 0
    total_ct = 0
    any_ok = False
    for (_label, _img_path, ckey), (blk, pt, ct, ok_i, status, reason) in zip(items, results):
        blocks.append(blk)
        total_pt += pt
        total_ct += ct
        if ok_i:
            any_ok = True
        src_key = ckey[0]
        page_match = re.search(r"#p(\d+)$", src_key)
        add_coverage(src_key[:page_match.start()] if page_match else src_key, status, page=int(page_match.group(1)) if page_match else None, reason=reason)
    merged = "\n\n".join(blocks) + capped_note
    index_state = getattr(agent, "_ocr_index_state", None)
    if not isinstance(index_state, dict):
        index_state = {}
        setattr(agent, "_ocr_index_state", index_state)
    idx = index_state.setdefault(id(env), {"by_source": {}, "by_ocr_path": {}})
    if ocr_file_index is not None:
        for (src_key, _sz, _mtime), (is_pro, content, saved_p) in ocr_file_index.items():
            if saved_p and saved_p.startswith("/tmp/work/ocr/"):
                src_path, page = src_key, None
                m_page = re.search(r"#p(\d+)$", src_key)
                if m_page:
                    src_path, page = src_key[:m_page.start()], int(m_page.group(1))
                _merge_ocr_index(idx, src_path, page, saved_p, src_key, "ocr", "v-pro" if is_pro else "v-swift", len(content))
    for (label, _img_path, ckey), (blk, _pt, _ct, ok_i, _status, _reason) in zip(items, results):
        if not ok_i:
            continue
        cached = vision_cache.get(ckey)
        saved_p = cached[1] if cached else ""
        if not saved_p.startswith("/tmp/work/ocr/"):
            continue
        src_key = ckey[0]
        m_page = re.search(r"#p(\d+)$", src_key)
        source_path, page = (src_key[:m_page.start()], int(m_page.group(1))) if m_page else (src_key, None)
        tier_header = blk.splitlines()[0] if blk else ""
        tier_m = re.search(r"\((v-pro(?: \(auto\))?|v-swift)\)", tier_header)
        idx_entry = ocr_file_index.get((source_path, ckey[1], ckey[2])) if ocr_file_index is not None else None
        if tier_m:
            tier = tier_m.group(1)
        elif idx_entry is not None:
            tier = "v-pro" if idx_entry[0] else "v-swift"
        else:
            tier = "unknown"
        full_text = cached[0] if cached else blk
        _merge_ocr_index(idx, source_path, page, saved_p, label, "ocr", tier, len(full_text))

    locks_state = getattr(agent, "_ocr_index_locks", None)
    if not isinstance(locks_state, dict):
        locks_state = {}
        setattr(agent, "_ocr_index_locks", locks_state)
    idx_lock = locks_state.setdefault(id(env), asyncio.Lock())

    async def _save_ocr_index() -> None:
        async with idx_lock:
            try:
                await agent._upload_text(env, "/tmp/work/ocr/index.json", json.dumps(idx, ensure_ascii=False, indent=2))
            except Exception:
                pass

    if len(merged) <= 5500:
        warning = coverage_warning()
        if warning:
            merged += "\n\n" + warning
        await _save_ocr_index()
        return merged, any_ok, total_pt, total_ct

    summary_rows: list[str] = []
    err_blocks: list[str] = list(errors)
    if text_blocks:
        tb_raw = "\n\n".join(text_blocks)
        tb_id = hashlib.sha1(tb_raw.encode("utf-8", "ignore")).hexdigest()[:12]
        tb_path = f"/tmp/work/ocr/pdf_text_{tb_id}.txt"
        try:
            await agent._upload_text(env, tb_path, tb_raw)
        except Exception:
            tb_path = "(chưa lưu)"
        if tb_path.startswith("/tmp/work/ocr/"):
            idx.setdefault("by_ocr_path", {})[tb_path] = {
                "source_path": "pdftotext", "page": None,
                "label": f"pdftotext ({len(text_blocks)} trang)", "kind": "pdftotext",
                "tier": "pdftotext", "chars": len(tb_raw),
            }
        tb_snip = re.sub(r"\s+", " ", tb_raw.strip())[:140].replace("|", "/")
        summary_rows.append(
            f"| pdftotext ({len(text_blocks)} trang) | {len(tb_raw)} ký tự / {tb_raw.count(chr(10)) + 1} dòng | `{tb_path}` | {tb_snip} |"
        )
    for (lbl, _ip, ck), (blk, _pt, _ct, ok_i, _status, _reason) in zip(items, results):
        if not ok_i:
            err_blocks.append(blk)
            continue
        cached_e = vision_cache.get(ck)
        if cached_e is None and ocr_file_index is not None:
            prev_e = ocr_file_index.get((ck[0], ck[1], ck[2]))
            if prev_e is not None:
                cached_e = (prev_e[1], prev_e[2])
        full_txt = cached_e[0] if cached_e else blk
        saved_p = cached_e[1] if cached_e else "(chưa lưu)"
        src_sz = src_stats.get(ck[0].split("#p", 1)[0])
        sz_tag = f"{src_sz[0]}B, " if src_sz else ""
        n_lines = full_txt.count("\n") + 1
        snip = re.sub(r"\s+", " ", full_txt.strip())[:140].replace("|", "/")
        lbl_safe = str(lbl).replace("|", "/")
        summary_rows.append(
            f"| `{lbl_safe}` | {sz_tag}{len(full_txt)} ký tự / {n_lines} dòng | `{saved_p}` | {snip} |"
        )
    header = (
        f"[TÓM TẮT OCR ({len(results)} ảnh/trang, tổng gốc {len(merged)} ký tự > 5500 — "
        "toàn văn đã lưu tại `/tmp/work/ocr/*.txt`; tra cứu nguồn bằng `/tmp/work/ocr/index.json` hoặc `vnpt_kit.ocr_index()`)]\n"
        "| Nguồn | Kích thước | Tệp toàn văn | Trích ngắn |\n"
        "|---|---|---|---|\n"
        + "\n".join(summary_rows)
        + "\nDùng 1 script `exec_python` (hoặc gọi song song nhiều `read_file` trong 1 lượt) để đọc/parse các tệp `/tmp/work/ocr/*.txt` trên đĩa — KHÔNG đọc lẻ từng file mỗi lượt và KHÔNG gọi `extract_vision` lặp."
    )
    if err_blocks:
        header += "\n\n" + "\n\n".join(err_blocks)
    warning = coverage_warning()
    if warning:
        header += "\n\n" + warning
    await _save_ocr_index()
    return header + capped_note, any_ok, total_pt, total_ct
