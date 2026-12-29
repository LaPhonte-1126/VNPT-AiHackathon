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
) -> tuple[str, int, int, bool, list[str]]:
    unique = list(dict.fromkeys(paths))
    items: list[tuple[str, int | None, str, str]] = []
    pdf_notices: list[str] = []

    for path in unique:
        if path.lower().endswith(".pdf"):
            _visual_prompt = any(k in (prompt or "").lower() for k in ("dấu", "ký", "tích", "mộc", "stamp", "sign", "check", "ảnh", "hình"))
            allow_pdftotext = (not high_precision) and (not _visual_prompt)
            probe_py = (
                "import json, shutil, subprocess\n"
                f"p = {path!r}\n"
                f"allow_text = {allow_pdftotext!r}\n"
                "pages = 20\n"
                "if shutil.which('pdfinfo'):\n"
                "  r = subprocess.run(['pdfinfo', p], capture_output=True, text=True, timeout=5)\n"
                "  for ln in (r.stdout or '').splitlines():\n"
                "    if ln.startswith('Pages:'):\n"
                "      v = ln.split(':', 1)[1].strip()\n"
                "      if v.isdigit(): pages = int(v)\n"
                "      break\n"
                "texts = {}\n"
                "scans = []\n"
                "has_pdftotext = bool(shutil.which('pdftotext'))\n"
                "has_pdfimages = bool(shutil.which('pdfimages'))\n"
                "img_pages = set()\n"
                "if allow_text and has_pdfimages:\n"
                "  try:\n"
                "    ir = subprocess.run(['pdfimages', '-list', p], capture_output=True, text=True, timeout=10)\n"
                "    if ir.returncode == 0:\n"
                "      for ln in (ir.stdout or '').splitlines()[2:]:\n"
                "        toks = ln.split()\n"
                "        if toks and toks[0].isdigit():\n"
                "          img_pages.add(int(toks[0]))\n"
                "    else:\n"
                "      img_pages = None\n"
                "  except Exception:\n"
                "    img_pages = None\n"
                "for pg in range(1, min(pages, 20) + 1):\n"
                "  if allow_text and has_pdftotext:\n"
                "    try:\n"
                "      t = subprocess.run(['pdftotext', '-layout', '-f', str(pg), '-l', str(pg), p, '-'], capture_output=True, text=True, timeout=8)\n"
                "      txt = (t.stdout or '').strip()\n"
                "      if t.returncode == 0 and len(''.join(txt.split())) >= 100 and txt.count('\\ufffd') <= 3:\n"
                "        has_embedded_img = (img_pages is None) or (pg in img_pages)\n"
                "        if not has_embedded_img:\n"
                "          texts[str(pg)] = txt\n"
                "          continue\n"
                "    except Exception:\n"
                "      pass\n"
                "  scans.append(pg)\n"
                "print(json.dumps({'total_pages': pages, 'texts': texts, 'scans': scans}, ensure_ascii=False))\n"
            )
            text_pages: dict[str, str] = {}
            scan_pages: list[int] | None = None
            total_pages = 0
            try:
                prc, pout, _ = await exec_fn("python3 -c " + shlex.quote(probe_py), 35)
                if prc == 0 and pout.strip():
                    pinfo = json.loads(pout.strip().splitlines()[-1])
                    total_pages = int(pinfo.get("total_pages") or 0)
                    text_pages = dict(pinfo.get("texts") or {})
                    scan_pages = [int(x) for x in (pinfo.get("scans") or [])]
            except (OSError, ValueError, json.JSONDecodeError, asyncio.TimeoutError):
                scan_pages = None
            if total_pages > 20:
                pdf_notices.append(f"[Lưu ý: PDF {os.path.basename(path)} có {total_pages} trang (>20); đã xử lý trang 1–20, dùng pdftoppm -f 21 nếu cần phần còn lại]")
            if scan_pages is not None and not scan_pages:
                for pg_k in sorted(text_pages, key=lambda x: int(x)):
                    items.append((path, int(pg_k), text_pages[pg_k], "text"))
                continue
            page_map: dict[int, tuple[str, str]] = {int(pg_k): (txt, "text") for pg_k, txt in text_pages.items()}
            dpi = 220 if high_precision else 150
            work = "/tmp/vnpt_ocr_pdf_" + re.sub(r"[^A-Za-z0-9]", "_", os.path.basename(path))[:40]
            prefix = work + "/p"
            f_start = min(scan_pages) if scan_pages else 1
            f_end = max(scan_pages) if scan_pages else 21
            cmd = (
                f"mkdir -p {shlex.quote(work)} && pdftoppm -png -r {dpi} -f {f_start} -l {f_end} "
                f"{shlex.quote(path)} {shlex.quote(prefix)} && ls -1 {shlex.quote(prefix)}* 2>/dev/null"
            )
            try:
                rc, out, err = await exec_fn(cmd, 35)
            except (OSError, ValueError, asyncio.TimeoutError) as exc:
                for pg in sorted(page_map):
                    items.append((path, pg, page_map[pg][0], "text"))
                items.append((path, f_start, "", f"Lỗi render PDF: {exc}"))
                continue
            if rc != 0:
                for pg in sorted(page_map):
                    items.append((path, pg, page_map[pg][0], "text"))
                items.append((path, f_start, "", f"Lỗi render PDF rc={rc}: {(err or out)[:300]}"))
                continue
            rendered = [line.strip() for line in out.splitlines()
                        if line.strip().lower().endswith((".png", ".jpg", ".jpeg"))]
            rendered.sort(key=lambda value: int(m.group(1)) if (m := re.search(r"-(\d+)\.(?:png|jpe?g)$", value)) else 0)
            if scan_pages is None and len(rendered) > 20:
                pdf_notices.append(f"[Lưu ý: PDF {os.path.basename(path)} có >20 trang; đã render trang 1–20, dùng pdftoppm -f 21 nếu cần phần còn lại]")
            scan_set = set(scan_pages) if scan_pages is not None else None
            for idx_r, image_path in enumerate(rendered):
                m_pg = re.search(r"-(\d+)\.(?:png|jpe?g)$", image_path)
                pg_num = int(m_pg.group(1)) if m_pg else (f_start + idx_r)
                if pg_num > 20:
                    continue
                if scan_set is not None and pg_num not in scan_set:
                    continue
                page_map[pg_num] = (image_path, "image")
            for pg_num in sorted(page_map):
                val, kind = page_map[pg_num]
                items.append((path, pg_num, val, kind))
        else:
            items.append((path, None, path, "image"))

    flash = models.get("v-flash") or models.get("flash")
    swift = models.get("v-swift") or models.get("swift")
    pro = models.get("v-pro") or models.get("pro")
    model = pro if high_precision and pro else flash or pro
    if not model:
        return "Không tìm thấy model vision.", 0, 0, False, []
    batch_started = time.monotonic()
    batch_budget = min(180.0, max(35.0, remaining_sec - 150.0))

    def rem() -> float:
        return max(0.0, min(remaining_sec, batch_budget) - (time.monotonic() - batch_started))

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
    index: dict[str, Any] = {"by_source": {}, "by_ocr_path": {}}
    blocks, segments = [], {}
    pt = ct = 0
    saw_rate_limit = False
    ocr_paths: list[str] = []
    ok_count = 0
    err_429_count = 0
    pack_size = 1 if high_precision else 4

    text_items = [(src, pg, val) for src, pg, val, kind in items if kind == "text"]
    image_items = [(src, pg, val, kind) for src, pg, val, kind in items if kind == "image"]
    reocr_cap = 8 if len(image_items) > 12 else len(image_items)
    reocr_used = [0]
    sem = asyncio.Semaphore(2)

    async def process_chunk(chunk):
        async with sem:
            if rem() <= 5.0:
                skipped = [(s, p, ip, b"") for s, p, ip, k in chunk if k == "image"]
                if not skipped:
                    return None
                return {
                    "valid": skipped,
                    "texts": ["[OCR ERROR timeout_budget] (Hết ngân sách thời gian lô OCR — chia nhỏ số tệp nếu cần)"] * len(skipped),
                    "chunk_rate_limited": False,
                    "chunk_had_429": False,
                    "single_429_indices": set(),
                    "chunk_model": model,
                    "pt_inc": 0,
                    "ct_inc": 0,
                    "ok_chunk": 0,
                    "err_429_chunk": 0,
                    "saw_429": False,
                    "page_models": [model] * len(skipped),
                }
            valid = []
            for source, page, image_path, kind in chunk:
                if kind != "image":
                    continue
                result = read_bytes_fn(image_path)
                raw = await result if hasattr(result, "__await__") else result
                if raw:
                    valid.append((source, page, image_path, raw))
            if not valid:
                return None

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
            while attempt <= 1:
                try:
                    await pacer.acquire(chunk_model, pass1_est, remaining_sec=rem(), role=_model_role(chunk_model, models))
                    extra_kw = {"reasoning_effort": "low"} if (pro and chunk_model == pro) else {}
                    response = await asyncio.wait_for(
                        client.chat.completions.create(model=chunk_model, temperature=0.0, max_tokens=3072, messages=[{"role": "user", "content": content}], **extra_kw),
                        timeout=min(45.0, max(5.0, rem())),
                    )
                    response_text = (response.choices[0].message.content or "") if response.choices else ""
                    usage = getattr(response, "usage", None)
                    pt_inc = int(getattr(usage, "prompt_tokens", 0) or 0)
                    ct_inc = int(getattr(usage, "completion_tokens", 0) or 0)
                    chunk_rate_limited = False
                    pacer.record_usage(chunk_model, pt_inc + ct_inc, role=_model_role(chunk_model, models))
                    break
                except (RateLimitError, APITimeoutError, APIError, asyncio.TimeoutError, OSError, ValueError) as exc:
                    if isinstance(exc, RateLimitError) or _is_429(exc):
                        saw_429_local = True
                        chunk_rate_limited = True
                        chunk_had_429 = True
                        delay = rate_limit_delay_sec(exc, 0, rem())
                        pacer.mark_429(chunk_model, max(delay, 5.0))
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
                            if alt and alt != chunk_model and rem() >= 25:
                                chunk_model = alt
                                attempt += 1
                                continue
                            if delay > 0 and rem() - delay >= 25:
                                await asyncio.sleep(delay)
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
                    pt_before = pt_inc
                    ct_before = ct_inc
                    try:
                        await pacer.acquire(pro, pass1_est, remaining_sec=rem(), role=_model_role(pro, models))
                        response = await asyncio.wait_for(
                            client.chat.completions.create(model=pro, temperature=0.0, max_tokens=3072, messages=[{"role": "user", "content": content}]),
                            timeout=min(45.0, max(5.0, rem())),
                        )
                        parsed[i] = strip_ocr_chatter((response.choices[0].message.content or "") if response.choices else "") or None
                        usage = getattr(response, "usage", None)
                        pt_inc += int(getattr(usage, "prompt_tokens", 0) or 0)
                        ct_inc += int(getattr(usage, "completion_tokens", 0) or 0)
                        pacer.record_usage(pro, (pt_inc - pt_before) + (ct_inc - ct_before), role=_model_role(pro, models))
                    except (RateLimitError, APITimeoutError, APIError, asyncio.TimeoutError, OSError, ValueError) as exc:
                        if isinstance(exc, RateLimitError) or _is_429(exc):
                            saw_429_local = True
                            pacer.mark_429(pro, max(rate_limit_delay_sec(exc, 0, rem()), 5.0))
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
                pt_before = pt_inc
                ct_before = ct_inc
                try:
                    await pacer.acquire(chunk_model, 1500, remaining_sec=rem(), role=_model_role(chunk_model, models))
                    response = await asyncio.wait_for(
                        client.chat.completions.create(model=chunk_model, temperature=0.0, max_tokens=3072, messages=[{"role": "user", "content": single}]),
                        timeout=min(45.0, max(5.0, rem())),
                    )
                    parsed[i] = strip_ocr_chatter((response.choices[0].message.content or "") if response.choices else "") or None
                    usage = getattr(response, "usage", None)
                    pt_inc += int(getattr(usage, "prompt_tokens", 0) or 0)
                    ct_inc += int(getattr(usage, "completion_tokens", 0) or 0)
                    pacer.record_usage(chunk_model, (pt_inc - pt_before) + (ct_inc - ct_before), role=_model_role(chunk_model, models))
                except (RateLimitError, APITimeoutError, APIError, asyncio.TimeoutError, OSError, ValueError) as exc:
                    if isinstance(exc, RateLimitError) or _is_429(exc):
                        saw_429_local = True
                        pacer.mark_429(chunk_model, max(rate_limit_delay_sec(exc, 0, rem()), 5.0))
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
                        and pro and rem() >= 25
                        and not already_pro_dual
                        and reocr_used[0] < reocr_cap
                        and any(tag in text.lower() for tag in tags)):
                    reocr_used[0] += 1
                    pt_before = pt_inc
                    ct_before = ct_inc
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
                                temperature=0.0,
                                max_tokens=3072,
                                messages=[{"role": "user", "content": content_msgs}],
                            ),
                            timeout=min(45.0, max(5.0, rem())),
                        )
                        reocr = strip_ocr_chatter((response.choices[0].message.content or "") if response.choices else "")
                        if reocr:
                            text = reocr
                            page_models[i] = pro
                        usage = getattr(response, "usage", None)
                        pt_inc += int(getattr(usage, "prompt_tokens", 0) or 0)
                        ct_inc += int(getattr(usage, "completion_tokens", 0) or 0)
                        pacer.record_usage(pro, (pt_inc - pt_before) + (ct_inc - ct_before), role=_model_role(pro, models))
                    except (RateLimitError, APITimeoutError, APIError, asyncio.TimeoutError, OSError, ValueError) as exc:
                        if isinstance(exc, RateLimitError) or _is_429(exc):
                            saw_429_local = True
                            pacer.mark_429(pro, max(rate_limit_delay_sec(exc, 0, rem()), 5.0))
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
                "saw_429": saw_429_local,
                "page_models": page_models,
            }

    chunks = [image_items[start:start + pack_size] for start in range(0, len(image_items), pack_size)]
    chunk_results = await asyncio.gather(*[process_chunk(chunk) for chunk in chunks]) if chunks else []

    out_records: list[tuple[str, int, str, str, str]] = []
    for src, pg, txt in text_items:
        out_records.append((src, pg or 1, txt, "pdftotext", "pdftotext"))

    for result in chunk_results:
        if result is None:
            continue
        pt += result["pt_inc"]
        ct += result["ct_inc"]
        ok_count += result["ok_chunk"]
        err_429_count += result["err_429_chunk"]
        if result["saw_429"]:
            saw_rate_limit = True

        valid = result["valid"]
        texts = result["texts"]
        chunk_model = result["chunk_model"]
        page_models = result.get("page_models", [])

        for i, (source, page, image_path, raw) in enumerate(valid):
            text = texts[i]
            page_number = page or 1
            pm = page_models[i] if i < len(page_models) else chunk_model
            pm = pm or chunk_model
            if pm == pro and pro:
                tier = "v-pro"
            elif pm == flash and flash:
                tier = "v-flash"
            else:
                tier = "v-swift"
            out_records.append((source, page_number, text, "ocr", tier))

    order_map = {src: idx for idx, src in enumerate(unique)}
    out_records.sort(key=lambda rec: (order_map.get(rec[0], 999), rec[1]))
    for source, page_number, text, rec_kind, tier in out_records:
        segments[(source, page_number)] = text
        slug = _slug(source)
        ocr_path = f"/tmp/work/ocr/{slug}_p{page_number}.txt"
        await upload_text_fn(ocr_path, text)
        ocr_paths.append(ocr_path)
        label = f"{source} p{page_number}" if (source.lower().endswith(".pdf") or page_number > 1) else source
        record = {"source_path": source, "page": page_number, "label": label,
                  "kind": rec_kind, "tier": tier, "chars": len(text)}
        index["by_ocr_path"][ocr_path] = record
        index["by_source"].setdefault(source, []).append({
            "page": page_number, "ocr_path": ocr_path, "label": record["label"],
            "kind": rec_kind, "tier": tier, "chars": len(text),
        })
        blocks.append(f"=== {record['label']} ({tier}) ===\n{text}")
    ok_count += len(text_items)

    try:
        await upload_text_fn("/tmp/work/ocr/index.json", json.dumps(index, ensure_ascii=False, indent=2))
    except (OSError, ValueError):
        pass
    text_note = f", pdftotext={len(text_items)}" if text_items else ""
    _summary = f"[OCR: {len(ocr_paths)} trang -> /tmp/work/ocr/index.json | ok={ok_count}{text_note}, err_429={err_429_count}]"
    if pdf_notices:
        _summary = " ".join(pdf_notices) + " " + _summary
    return (_summary + "\n\n" + "\n\n".join(blocks)), pt, ct, saw_rate_limit, ocr_paths
