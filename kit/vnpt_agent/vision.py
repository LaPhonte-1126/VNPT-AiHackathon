from __future__ import annotations

import asyncio
import base64
import datetime as dt
import json
import os
import re
import shlex
import time
from typing import Any, Awaitable, Callable

from openai import APIError, APITimeoutError, RateLimitError

from .llm import _model_role, pacer


_MARKER = re.compile(r"<<<VNPT_DOC_(\d+)>>>")
_PREAMBLE = re.compile(
    r"^(?:dưới đây(?: là| là nội dung)?|đây là nội dung|nội dung trích xuất"
    r"|sure[,!]?|here(?:'s| is)(?: the)?(?: extracted text| transcription| text| document)?"
    r"|of course|certainly|chắc chắn|bản trích xuất)",
    re.I,
)
_OUTRO = re.compile(
    r"(?:hãy cho tôi biết|feel free|please (?:let me know|ask)|would you like|hope (?:this|that) helps)",
    re.I,
)


def strip_ocr_chatter(text: str) -> str:
    original = text.strip()
    lines = text.strip().splitlines()
    while lines:
        line = lines[0].strip()
        if not line:
            lines.pop(0)
        elif _PREAMBLE.match(line):
            lines.pop(0)
        else:
            break
    while lines:
        line = lines[-1].strip()
        if not line:
            lines.pop()
        elif _OUTRO.search(line) and (len(line) < 180 or "?" in line):
            lines.pop()
        else:
            break
    return "\n".join(lines).strip()


def _parse_packed_ocr_response(text: str, count: int) -> list[str | None]:
    matches = list(_MARKER.finditer(text))
    parsed: list[str | None] = [None] * count
    used: set[int] = set()
    for match in matches:
        index = int(match.group(1))
        if index not in range(count) or index in used:
            continue
        used.add(index)
        end = next((other.start() for other in matches if other.start() > match.start()), len(text))
        segment = strip_ocr_chatter(text[match.end():end])
        if segment:
            parsed[index] = segment
    return parsed


def rate_limit_delay_sec(exc: Exception, attempt: int, remaining_sec: float) -> float:
    is_429 = getattr(exc, "status_code", None) == 429 or "429" in str(exc)
    if is_429:
        boundary = 60 - dt.datetime.now().second + 2
        return max(0.0, min(float(boundary), max(0.0, remaining_sec - 25.0)))
    return min(float((3, 6, 12, 20)[max(0, min(attempt, 3))]), max(0.0, remaining_sec))


def _is_429(exc: Exception) -> bool:
    return getattr(exc, "status_code", None) == 429 or "429" in str(exc)


def _slug(path: str) -> str:
    slug = re.sub(r"[^A-Za-z0-9_.-]+", "_", os.path.basename(path)).strip("._")
    return slug[:80] or "document"


def _url(raw: bytes) -> str:
    return "data:image/png;base64," + base64.b64encode(raw).decode("ascii")


def _enhance_image_bytes(raw: bytes, *, upscale_small: bool = True) -> bytes | None:
    try:
        import io
        from PIL import Image, ImageEnhance, ImageOps
    except (ImportError, OSError, ValueError):
        return None
    try:
        img = Image.open(io.BytesIO(raw)).convert("L")
        if upscale_small and max(img.width, img.height) < 1600:
            scale = min(2.0, 2400.0 / max(img.width, img.height))
            img = img.resize(
                (max(1, int(img.width * scale)), max(1, int(img.height * scale))),
                Image.Resampling.LANCZOS,
            )
        img = ImageOps.autocontrast(img, cutoff=1)
        img = ImageEnhance.Sharpness(img).enhance(1.6)
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        return buf.getvalue()
    except (ImportError, OSError, ValueError):
        return None


async def extract_vision_batch(
    client,
    models: dict,
    exec_fn: Callable[[str, int], Awaitable[tuple[int, str, str]]],
    upload_text_fn: Callable[[str, str], Awaitable[None]],
    read_bytes_fn,
    paths: list[str],
    *,
    prompt: str = "",
    high_precision: bool = False,
    remaining_sec: float = 300.0,
    usage_by_model: dict[str, list[int]] | None = None,
) -> tuple[str, int, int, bool, list[str]]:
    unique = list(dict.fromkeys(paths))
    items: list[tuple[str, int | None, str, str]] = []
    pdf_notices: list[str] = []
    input_errors: list[str] = []

    index: dict[str, Any] = {"by_source": {}, "by_ocr_path": {}}
    try:
        prev_idx_res = read_bytes_fn("/tmp/work/ocr/index.json")
        prev_idx_raw = await prev_idx_res if hasattr(prev_idx_res, "__await__") else prev_idx_res
        if prev_idx_raw:
            parsed_idx = json.loads(prev_idx_raw.decode("utf-8", "replace"))
            if isinstance(parsed_idx, dict):
                if isinstance(parsed_idx.get("by_source"), dict):
                    index["by_source"] = parsed_idx["by_source"]
                if isinstance(parsed_idx.get("by_ocr_path"), dict):
                    index["by_ocr_path"] = parsed_idx["by_ocr_path"]
    except (OSError, ValueError, TypeError, json.JSONDecodeError):
        pass

    blocks, segments = [], {}
    pt = ct = 0
    saw_rate_limit = False
    ocr_paths: list[str] = []
    ok_count = 0
    err_429_count = 0
    cached_count = 0
    skipped_budget_count = 0
    uncertain_count = 0

    uncached_pdfs: list[str] = []
    for path in unique:
        src_entries = index["by_source"].get(path)
        if isinstance(src_entries, list) and src_entries:
            cached_pages: list[tuple[int | None, str, str, str]] = []
            all_valid = True
            for ent in src_entries:
                if not isinstance(ent, dict):
                    all_valid = False
                    break
                ep = ent.get("ocr_path")
                if not ep or ent.get("tier") == "error":
                    all_valid = False
                    break
                if high_precision and ent.get("tier") != "v-pro":
                    all_valid = False
                    break
                try:
                    c_res = read_bytes_fn(ep)
                    c_raw = await c_res if hasattr(c_res, "__await__") else c_res
                    c_txt = c_raw.decode("utf-8", "replace").strip() if c_raw else ""
                except (OSError, ValueError, TypeError):
                    c_txt = ""
                if not c_txt or c_txt.startswith(("[OCR ERROR ", "[OCR DỪNG SỚM")):
                    all_valid = False
                    break
                pg = ent.get("page")
                lbl = ent.get("label") or (f"{path} p{pg}" if pg is not None else path)
                cached_pages.append((pg, ep, lbl, c_txt))
            if all_valid and cached_pages:
                for pg, ep, lbl, c_txt in cached_pages:
                    segments[(path, pg)] = c_txt
                    ocr_paths.append(ep)
                    ok_count += 1
                    cached_count += 1
                    if any(tag in c_txt.lower() for tag in ("[mờ]", "[nghi ngờ", "[không đọc được]")):
                        uncertain_count += 1
                    blocks.append(f"=== {lbl} (cache) ===\n{c_txt}")
                continue
        if path.lower().endswith(".pdf"):
            uncached_pdfs.append(path)
        else:
            items.append((path, None, path, "image"))

    if uncached_pdfs:
        render_sem = asyncio.Semaphore(4)
        dpi = 220 if high_precision else 150

        async def render_pdf(pdf_path: str):
            work = "/tmp/vnpt_ocr_pdf_" + re.sub(r"[^A-Za-z0-9]", "_", os.path.basename(pdf_path))[:40]
            prefix = work + "/p"
            cmd = (
                f"mkdir -p {shlex.quote(work)} && pdftoppm -png -r {dpi} -f 1 -l 21 "
                f"{shlex.quote(pdf_path)} {shlex.quote(prefix)} && ls -1 {shlex.quote(prefix)}* 2>/dev/null"
            )
            async with render_sem:
                try:
                    rc, out, err = await exec_fn(cmd, 35)
                except (OSError, ValueError, asyncio.TimeoutError) as exc:
                    return pdf_path, None, f"=== {pdf_path} ===\nLỗi render PDF: {exc}"
            if rc != 0:
                return pdf_path, None, f"=== {pdf_path} ===\nLỗi render PDF rc={rc}: {(err or out)[:300]}"
            rendered = [line.strip() for line in out.splitlines()
                        if line.strip().lower().endswith((".png", ".jpg", ".jpeg"))]
            rendered.sort(key=lambda value: int(m.group(1)) if (m := re.search(r"-(\d+)\.(?:png|jpe?g)$", value)) else 0)
            if not rendered:
                return pdf_path, None, f"=== {pdf_path} ===\nLỗi render PDF: pdftoppm hoàn thành rc=0 nhưng không tạo ảnh nào cho {pdf_path}"
            return pdf_path, rendered, None

        rendered_list = await asyncio.gather(*[render_pdf(p) for p in uncached_pdfs])
        for pdf_path, rendered, err_msg in rendered_list:
            if err_msg is not None or rendered is None:
                input_errors.append(err_msg or f"=== {pdf_path} ===\nLỗi render PDF")
                continue
            if len(rendered) > 20:
                pdf_notices.append(f"[Lưu ý: PDF {os.path.basename(pdf_path)} có >20 trang; đã render trang 1–20, dùng pdftoppm -f 21 nếu cần phần còn lại]")
            for page, image_path in enumerate(rendered[:20], 1):
                items.append((pdf_path, page, image_path, "image"))

    flash = models.get("v-flash") or models.get("flash")
    swift = models.get("v-swift") or models.get("swift")
    pro = models.get("v-pro") or models.get("pro")
    model = pro if high_precision and pro else flash or pro
    if not model:
        return "Không tìm thấy model vision.", 0, 0, False, []
    batch_started = time.monotonic()
    batch_budget = min(75.0, max(15.0, float(remaining_sec) - 45.0))

    def rem() -> float:
        return max(0.0, batch_budget - (time.monotonic() - batch_started))

    base_prompt = (
        "KHÔNG chào hỏi, mở đầu, kết luận hay giải thích; bắt đầu ngay bằng nội dung tài liệu. "
        "Trích xuất nguyên văn, giữ bảng Markdown, số, dấu thanh và tên riêng. "
        "Nếu chữ khó đọc, dùng `[mờ]` hoặc `[nghi ngờ dấu]`; không đoán dấu. "
        "Với số tiền: đối chiếu số với dòng viết bằng chữ và tổng cộng các dòng (nếu có). "
        "Với họ tên / người nộp / người ký: đối chiếu thêm ở mục chữ ký, họ tên cuối trang, con dấu hoặc thông tin tài khoản (nếu có). "
        "Với mã số, số phiếu, ngày tháng: chú ý tránh nhầm bụi giấy/dấu chấm thừa dính vào chữ số (vd. `123.4` vs `1234`), đối chiếu quy luật dãy số liền kề nếu có nhiều tài liệu cùng loại. "
        "Các nét viết tay và dấu tiếng Việt dễ nhầm (`d/đ/t`, `m/n`, `0/6/8`, `1/7`, `3/5/8`, hỏi/ngã/sắc/huyền/nặng): nếu không chắc chắn, gắn `[mờ]` hoặc `[nghi ngờ dấu]` ngay cạnh từ/số đó để kiểm tra lại, tuyệt đối không tự đoán. "
        "Nếu nét/dấu dính hoặc mờ nhập nhau (vd. dấu thanh dính vào nét chữ), ghi cách đọc chính và thêm `[nghi ngờ dấu]` ngay cạnh trường đó (không chỉ ghi chú chung ở cuối). "
        + (prompt.strip() + "\n" if prompt.strip() else "")
    )
    auto_reocr_left = [4]
    batch_saw_429 = [False]
    pack_size = 1 if high_precision else 4

    pending_items: list[tuple[str, int | None, str, str]] = []
    for source, page, image_path, kind in items:
        ocr_path = f"/tmp/work/ocr/{_slug(source)}_p{page or 1}.txt"
        existing_rec = index["by_ocr_path"].get(ocr_path)
        tier_ok = isinstance(existing_rec, dict) and existing_rec.get("tier") != "error" and (
            (not high_precision) or existing_rec.get("tier") == "v-pro"
        )
        used_cache = False
        if tier_ok:
            try:
                cached_res = read_bytes_fn(ocr_path)
                cached_raw = await cached_res if hasattr(cached_res, "__await__") else cached_res
                if cached_raw:
                    cached_text = cached_raw.decode("utf-8", "replace").strip()
                    if cached_text and not cached_text.startswith(("[OCR ERROR ", "[OCR DỪNG SỚM")):
                        segments[(source, page)] = cached_text
                        ocr_paths.append(ocr_path)
                        ok_count += 1
                        cached_count += 1
                        if any(tag in cached_text.lower() for tag in ("[mờ]", "[nghi ngờ", "[không đọc được]")):
                            uncertain_count += 1
                        label = existing_rec.get("label") or (f"{source} p{page}" if page is not None else source)
                        blocks.append(f"=== {label} (cache) ===\n{cached_text}")
                        used_cache = True
            except (OSError, ValueError, TypeError):
                used_cache = False
        if not used_cache:
            pending_items.append((source, page, image_path, kind))

    sem = asyncio.Semaphore(2 if high_precision else 3)

    async def process_chunk(chunk):
        if rem() < 8.0:
            return {
                "valid": [(s, p, ip, b"") for s, p, ip, k in chunk if k == "image"],
                "texts": [
                    "[OCR DỪNG SỚM vì giới hạn thời gian — ưu tiên xử lý các trang đã đọc và ghi /app/output/*]"
                    for _, _, _, k in chunk if k == "image"
                ],
                "chunk_rate_limited": False,
                "chunk_had_429": False,
                "single_429_indices": set(),
                "chunk_model": model,
                "pt_inc": 0,
                "ct_inc": 0,
                "ok_chunk": 0,
                "err_429_chunk": 0,
                "skipped_budget_chunk": sum(1 for _, _, _, k in chunk if k == "image"),
                "saw_429": False,
                "page_models": [],
                "usage_by_model": {},
                "read_errors": [],
            }
        valid = []
        read_errors: list[tuple[str, str]] = []
        for source, page, image_path, kind in chunk:
            if kind != "image":
                continue
            result = read_bytes_fn(image_path)
            raw = await result if hasattr(result, "__await__") else result
            if raw:
                valid.append((source, page, image_path, raw))
            else:
                read_errors.append((image_path, f"[OCR ERROR read] (Không đọc được file ảnh: {image_path})"))
        if not valid:
            return {
                "valid": [], "texts": [], "chunk_rate_limited": False,
                "chunk_had_429": False, "single_429_indices": [],
                "chunk_model": model, "pt_inc": 0, "ct_inc": 0,
                "ok_chunk": 0, "err_429_chunk": 0, "skipped_budget_chunk": 0,
                "saw_429": False, "page_models": [], "usage_by_model": {},
                "read_errors": read_errors,
            }

        content: list[dict[str, Any]] = [{"type": "text", "text": base_prompt}]
        if len(valid) > 1:
            content[0]["text"] += (
                "\nCó nhiều ảnh đính kèm. Trích xuất riêng từng ảnh theo thứ tự:\n"
                + "\n".join(f"Ảnh {i + 1}: <<<VNPT_DOC_{i}>>>" for i in range(len(valid)))
                + "\nChỉ bắt đầu mỗi đoạn bằng marker tương ứng."
            )
        content.extend({"type": "image_url", "image_url": {"url": _url(raw)}} for *_, raw in valid)

        sent_dual_pass1 = False
        pass1_est = 1500 * len(valid)
        if high_precision and len(valid) == 1:
            pass1_enh = _enhance_image_bytes(valid[0][3], upscale_small=True)
            if pass1_enh is not None:
                content.append({"type": "image_url", "image_url": {"url": _url(pass1_enh)}})
                content[0]["text"] += "\nẢnh 1: bản gốc (giữ màu mực/con dấu); Ảnh 2: bản phóng nét & tăng tương phản để soi dấu và nét chữ nhỏ."
                pass1_est = 3000
                sent_dual_pass1 = True
            else:
                pass1_est = 1500
        else:
            sent_dual_pass1 = False
            pass1_est = 1500 * len(valid)

        response_text = ""
        chunk_rate_limited = False
        chunk_had_429 = False
        saw_429_local = False
        pt_inc = 0
        ct_inc = 0
        chunk_usage: dict[str, list[int]] = {}
        ok_chunk = 0
        err_429_chunk = 0
        attempt = 0
        chunk_model = model
        page_models: list[str] = []
        if pacer.cooldown_left(chunk_model) > 0:
            if not (high_precision and pro and chunk_model == pro):
                order = (swift, flash) if "pro" in chunk_model.lower() else ((flash, pro) if "swift" in chunk_model.lower() else (swift, pro))
                alt0 = next((m for m in order if m and m != chunk_model and pacer.cooldown_left(m) <= 0), None)
                if alt0:
                    chunk_model = alt0
        async with sem:
            if rem() < 8.0:
                return {
                    "valid": valid,
                    "texts": [
                        "[OCR DỪNG SỚM vì giới hạn thời gian — ưu tiên xử lý các trang đã đọc và ghi /app/output/*]"
                        for _ in valid
                    ],
                    "chunk_rate_limited": False,
                    "chunk_had_429": False,
                    "single_429_indices": set(),
                    "chunk_model": chunk_model,
                    "pt_inc": 0,
                    "ct_inc": 0,
                    "ok_chunk": 0,
                    "err_429_chunk": 0,
                    "skipped_budget_chunk": len(valid),
                    "saw_429": False,
                    "page_models": [],
                    "usage_by_model": {},
                    "read_errors": read_errors,
                }
            while attempt <= 1:
                try:
                    await pacer.acquire(chunk_model, pass1_est, remaining_sec=rem(), role=_model_role(chunk_model, models))
                    extra_kw = {"reasoning_effort": "low"} if (pro and chunk_model == pro) else {}
                    response = await asyncio.wait_for(
                        client.chat.completions.create(model=chunk_model, messages=[{"role": "user", "content": content}], **extra_kw),
                        timeout=min(45.0, max(5.0, rem())),
                    )
                    response_text = (response.choices[0].message.content or "") if response.choices else ""
                    usage = getattr(response, "usage", None)
                    pt_inc = int(getattr(usage, "prompt_tokens", 0) or 0)
                    ct_inc = int(getattr(usage, "completion_tokens", 0) or 0)
                    chunk_rate_limited = False
                    pacer.record_usage(chunk_model, pt_inc + ct_inc, role=_model_role(chunk_model, models))
                    if pt_inc or ct_inc:
                        cu = chunk_usage.setdefault(chunk_model, [0, 0])
                        cu[0] += pt_inc
                        cu[1] += ct_inc
                    break
                except (RateLimitError, APITimeoutError, APIError, asyncio.TimeoutError, OSError, ValueError) as exc:
                    err_low = str(exc).lower()
                    exc_sc = getattr(exc, "status_code", None)
                    is_vk_or_5xx = (exc_sc == 400 and "virtual key expired" in err_low) or (exc_sc in (500, 502, 503, 504))
                    if isinstance(exc, RateLimitError) or _is_429(exc):
                        prev_batch_429 = batch_saw_429[0]
                        batch_saw_429[0] = True
                        saw_429_local = True
                        chunk_rate_limited = True
                        chunk_had_429 = True
                        delay = rate_limit_delay_sec(exc, 0, rem())
                        pacer.mark_429(chunk_model, max(delay, 5.0), err_text=str(exc))
                        if attempt == 0:
                            alt = None
                            if high_precision and pro and chunk_model == pro:
                                alt = None
                            elif "pro" in chunk_model.lower():
                                alt = swift
                            elif "swift" in chunk_model.lower():
                                alt = flash or pro
                            elif "flash" in chunk_model.lower():
                                alt = swift
                            if alt and alt != chunk_model and rem() >= 20 and pacer.cooldown_left(alt) <= 0:
                                chunk_model = alt
                                attempt += 1
                                continue
                            sleep_d = min(delay, 18.0)
                            if (not prev_batch_429) and sleep_d > 0 and rem() - sleep_d >= 20:
                                await asyncio.sleep(sleep_d)
                                attempt += 1
                                continue
                    elif is_vk_or_5xx and attempt == 0 and rem() >= 20:
                        pacer.record_usage(chunk_model, 0, role=_model_role(chunk_model, models))
                        await asyncio.sleep(2.5)
                        attempt += 1
                        continue
                    else:
                        pacer.record_usage(chunk_model, 0, role=_model_role(chunk_model, models))
                    break

            parsed = (_parse_packed_ocr_response(response_text, len(valid))
                      if len(valid) > 1 else [strip_ocr_chatter(response_text)])

            single_429_indices: set[int] = set()
            already_pro_dual = (high_precision and sent_dual_pass1 and chunk_model == pro and bool(pro))
            for i, missing in enumerate(parsed):
                if chunk_rate_limited:
                    continue
                if already_pro_dual:
                    if missing:
                        continue
                    # pass 1 dual-image pro trả rỗng -> retry 1 lần trên pro, tái dùng dual content, không reasoning_effort
                    if rem() < 25:
                        continue
                    try:
                        await pacer.acquire(pro, pass1_est, remaining_sec=rem(), role=_model_role(pro, models))
                        response = await asyncio.wait_for(
                            client.chat.completions.create(model=pro, messages=[{"role": "user", "content": content}]),
                            timeout=min(45.0, max(5.0, rem())),
                        )
                        parsed[i] = strip_ocr_chatter((response.choices[0].message.content or "") if response.choices else "") or None
                        usage = getattr(response, "usage", None)
                        d_pt = int(getattr(usage, "prompt_tokens", 0) or 0)
                        d_ct = int(getattr(usage, "completion_tokens", 0) or 0)
                        pt_inc += d_pt
                        ct_inc += d_ct
                        pacer.record_usage(pro, d_pt + d_ct, role=_model_role(pro, models))
                        if d_pt or d_ct:
                            cu = chunk_usage.setdefault(pro, [0, 0])
                            cu[0] += d_pt
                            cu[1] += d_ct
                    except (RateLimitError, APITimeoutError, APIError, asyncio.TimeoutError, OSError, ValueError) as exc:
                        if isinstance(exc, RateLimitError) or _is_429(exc):
                            saw_429_local = True
                            pacer.mark_429(pro, max(rate_limit_delay_sec(exc, 0, rem()), 5.0), err_text=str(exc))
                            single_429_indices.add(i)
                        else:
                            pacer.record_usage(pro, 0, role=_model_role(pro, models))
                            parsed[i] = f"[OCR ERROR {type(exc).__name__}] ({str(exc)[:120]})"
                            continue
                        parsed[i] = None
                    continue
                if missing:
                    continue
                if rem() < 25:
                    continue
                source, page, image_path, raw = valid[i]
                single = [
                    {"type": "text", "text": base_prompt},
                    {"type": "image_url", "image_url": {"url": _url(raw)}},
                ]
                try:
                    await pacer.acquire(chunk_model, 1500, remaining_sec=rem(), role=_model_role(chunk_model, models))
                    response = await asyncio.wait_for(
                        client.chat.completions.create(model=chunk_model, messages=[{"role": "user", "content": single}]),
                        timeout=min(45.0, max(5.0, rem())),
                    )
                    parsed[i] = strip_ocr_chatter((response.choices[0].message.content or "") if response.choices else "") or None
                    usage = getattr(response, "usage", None)
                    d_pt = int(getattr(usage, "prompt_tokens", 0) or 0)
                    d_ct = int(getattr(usage, "completion_tokens", 0) or 0)
                    pt_inc += d_pt
                    ct_inc += d_ct
                    pacer.record_usage(chunk_model, d_pt + d_ct, role=_model_role(chunk_model, models))
                    if d_pt or d_ct:
                        cu = chunk_usage.setdefault(chunk_model, [0, 0])
                        cu[0] += d_pt
                        cu[1] += d_ct
                except (RateLimitError, APITimeoutError, APIError, asyncio.TimeoutError, OSError, ValueError) as exc:
                    if isinstance(exc, RateLimitError) or _is_429(exc):
                        saw_429_local = True
                        pacer.mark_429(chunk_model, max(rate_limit_delay_sec(exc, 0, rem()), 5.0), err_text=str(exc))
                        single_429_indices.add(i)
                    else:
                        pacer.record_usage(chunk_model, 0, role=_model_role(chunk_model, models))
                        parsed[i] = f"[OCR ERROR {type(exc).__name__}] ({str(exc)[:120]})"
                        continue
                    parsed[i] = None

            texts = []
            page_models = [chunk_model] * len(valid)
            for i, (source, page, image_path, raw) in enumerate(valid):
                if chunk_rate_limited or i in single_429_indices:
                    text = "[OCR ERROR 429] (Lỗi 429 quá tải API — chưa OCR được trang này, hãy thử lại)"
                    err_429_chunk += 1
                else:
                    text = parsed[i] or "[OCR ERROR empty] (Không đọc được)"
                    if not text.startswith("[OCR ERROR "):
                        ok_chunk += 1
                tags = ("[mờ]", "[nghi ngờ dấu]", "[không đọc được]")
                if (not chunk_rate_limited and not chunk_had_429 and i not in single_429_indices
                        and pro and rem() >= 30 and auto_reocr_left[0] > 0
                        and not already_pro_dual
                        and any(tag in text.lower() for tag in tags)):
                    auto_reocr_left[0] -= 1
                    try:
                        reocr_raw = raw
                        # re-render at higher dpi for pdf pages (only if not already high_precision)
                        if page is not None and not high_precision:
                            hi_prefix = f"/tmp/vnpt_ocr_hi_{_slug(source)}_{page}_{i}"
                            try:
                                rc, _out, _err = await exec_fn(f"pdftoppm -png -r 240 -f {page} -l {page} -singlefile {shlex.quote(source)} {shlex.quote(hi_prefix)}", 25)
                                if rc == 0:
                                    try:
                                        hi_bytes = read_bytes_fn(hi_prefix + ".png")
                                        hi_bytes = await hi_bytes if hasattr(hi_bytes, "__await__") else hi_bytes
                                    finally:
                                        try:
                                            await exec_fn(f"rm -f {shlex.quote(hi_prefix + '.png')}", 5)
                                        except (OSError, ValueError, asyncio.TimeoutError):
                                            pass
                                    if hi_bytes:
                                        reocr_raw = hi_bytes
                            except (OSError, ValueError, asyncio.TimeoutError):
                                reocr_raw = raw
                        enh = _enhance_image_bytes(reocr_raw)
                        content_msgs = [
                            {"type": "text", "text": base_prompt},
                            {"type": "image_url", "image_url": {"url": _url(reocr_raw)}},
                        ]
                        if enh is not None:
                            content_msgs.append({"type": "image_url", "image_url": {"url": _url(enh)}})
                            content_msgs[0]["text"] += "\nẢnh 1: bản gốc (giữ màu mực/con dấu); Ảnh 2: bản tăng tương phản/làm nét để đối chiếu nét chữ mờ."
                        await pacer.acquire(pro, 3000 if enh is not None else 1500, remaining_sec=rem(), role=_model_role(pro, models))
                        response = await asyncio.wait_for(
                            client.chat.completions.create(
                                model=pro,
                                reasoning_effort="low",
                                messages=[{"role": "user", "content": content_msgs}],
                            ),
                            timeout=min(45.0, max(5.0, rem())),
                        )
                        reocr = strip_ocr_chatter((response.choices[0].message.content or "") if response.choices else "")
                        if reocr:
                            text = reocr
                            page_models[i] = pro
                        usage = getattr(response, "usage", None)
                        d_pt = int(getattr(usage, "prompt_tokens", 0) or 0)
                        d_ct = int(getattr(usage, "completion_tokens", 0) or 0)
                        pt_inc += d_pt
                        ct_inc += d_ct
                        pacer.record_usage(pro, d_pt + d_ct, role=_model_role(pro, models))
                        if d_pt or d_ct:
                            cu = chunk_usage.setdefault(pro, [0, 0])
                            cu[0] += d_pt
                            cu[1] += d_ct
                    except (RateLimitError, APITimeoutError, APIError, asyncio.TimeoutError, OSError, ValueError) as exc:
                        if isinstance(exc, RateLimitError) or _is_429(exc):
                            saw_429_local = True
                            pacer.mark_429(pro, max(rate_limit_delay_sec(exc, 0, rem()), 5.0), err_text=str(exc))
                        else:
                            pacer.record_usage(pro, 0, role=_model_role(pro, models))
                texts.append(text)

        return {
            "valid": valid,
            "texts": texts,
            "chunk_rate_limited": chunk_rate_limited,
            "chunk_had_429": chunk_had_429,
            "single_429_indices": single_429_indices,
            "chunk_model": chunk_model,
            "pt_inc": pt_inc,
            "ct_inc": ct_inc,
            "ok_chunk": ok_chunk,
            "err_429_chunk": err_429_chunk,
            "skipped_budget_chunk": 0,
            "saw_429": saw_429_local,
            "page_models": page_models,
            "usage_by_model": chunk_usage,
            "read_errors": read_errors,
        }

    chunks = [pending_items[start:start + pack_size] for start in range(0, len(pending_items), pack_size)]
    chunk_results = await asyncio.gather(*[process_chunk(chunk) for chunk in chunks]) if chunks else []

    err_input_count = 0
    for result in chunk_results:
        if result is None:
            continue
        pt += result["pt_inc"]
        ct += result["ct_inc"]
        ok_count += result["ok_chunk"]
        err_429_count += result["err_429_chunk"]
        skipped_budget_count += int(result.get("skipped_budget_chunk", 0) or 0)
        if result["saw_429"]:
            saw_rate_limit = True
        if usage_by_model is not None:
            for mk, mv in (result.get("usage_by_model") or {}).items():
                slot = usage_by_model.setdefault(mk, [0, 0])
                slot[0] += int(mv[0] or 0)
                slot[1] += int(mv[1] or 0)

        valid = result["valid"]
        texts = result["texts"]
        chunk_model = result["chunk_model"]
        page_models = result.get("page_models", [])

        for image_path, err in result.get("read_errors", []):
            blocks.append(f"=== {image_path} ===\n{err}")
            err_input_count += 1

        to_upload: list[tuple[str, str]] = []
        for i, (source, page, image_path, raw) in enumerate(valid):
            text = texts[i]
            segments[(source, page)] = text
            slug = _slug(source)
            page_number = page or 1
            ocr_path = f"/tmp/work/ocr/{slug}_p{page_number}.txt"
            if text.startswith("[OCR DỪNG SỚM"):
                label = f"{source} p{page}" if page is not None else source
                blocks.append(f"=== {label} ===\n{text}")
                continue
            is_err = text.startswith("[OCR ERROR ")
            if not is_err and any(
                tag in text.lower() for tag in ("[mờ]", "[nghi ngờ", "[không đọc được]")
            ):
                uncertain_count += 1
            to_upload.append((ocr_path, text))
            ocr_paths.append(ocr_path)
            pm = page_models[i] if i < len(page_models) else chunk_model
            pm = pm or chunk_model
            if is_err:
                tier = "error"
            elif pm == pro and pro:
                tier = "v-pro"
            elif pm == flash and flash:
                tier = "v-flash"
            else:
                tier = "v-swift"
            record = {"source_path": source, "page": page, "label": f"{source} p{page}" if page is not None else source,
                      "kind": "ocr", "tier": tier, "chars": len(text)}
            index["by_ocr_path"][ocr_path] = record
            src_list = index["by_source"].setdefault(source, [])
            entry = {
                "page": page, "ocr_path": ocr_path, "label": record["label"],
                "kind": "ocr", "tier": tier, "chars": len(text),
            }
            replaced = False
            for j, prev_entry in enumerate(src_list):
                if isinstance(prev_entry, dict) and prev_entry.get("page") == page:
                    src_list[j] = entry
                    replaced = True
                    break
            if not replaced:
                src_list.append(entry)
            blocks.append(f"=== {record['label']} ===\n{text}")

        if to_upload:
            up_sem = asyncio.Semaphore(6)

            async def _up(up_path: str, up_text: str):
                async with up_sem:
                    await upload_text_fn(up_path, up_text)

            await asyncio.gather(*[_up(p, t) for p, t in to_upload])

    for block in input_errors:
        blocks.append(block)
        err_input_count += 1

    try:
        await upload_text_fn("/tmp/work/ocr/index.json", json.dumps(index, ensure_ascii=False, indent=2))
    except (OSError, ValueError):
        pass
    extra_parts = []
    if cached_count:
        extra_parts.append(f"cached={cached_count}")
    if skipped_budget_count:
        extra_parts.append(f"skipped_budget={skipped_budget_count}")
    extra_suffix = (", " + ", ".join(extra_parts)) if extra_parts else ""
    _summary = f"[OCR: {len(ocr_paths)} trang -> /tmp/work/ocr/index.json | ok={ok_count}, err_429={err_429_count}, err_input={err_input_count}{extra_suffix}]"
    if not high_precision and ok_count > 0:
        if uncertain_count > 0:
            _summary += (
                f" (Có {uncertain_count} trang có [mờ]/[nghi ngờ dấu] — KHÔNG chốt số phiếu, ngày, tiền hay chữ viết tay "
                "từ các trang đó trước khi xác minh bằng high_precision=True)"
            )
        else:
            _summary += (
                " (OCR high_precision=False sạch, không có [mờ]/[nghi ngờ]; chỉ cần high_precision=True "
                "nếu trang có chữ viết tay, ảnh chụp mờ hoặc số/dấu quan trọng nghi ngờ)"
            )
    if skipped_budget_count > 0:
        _summary += " [DỪNG SỚM để giữ thời gian ghi /app/output/*]"
    if pdf_notices:
        _summary = " ".join(pdf_notices) + " " + _summary
    return (_summary + "\n\n" + "\n\n".join(blocks)), pt, ct, saw_rate_limit, ocr_paths
