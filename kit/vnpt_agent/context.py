"""Minimal, factual context card and bounded message compaction."""
from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field
from typing import Any

from openai import APIError, APITimeoutError, RateLimitError


@dataclass
class StateCard:
    pinned: dict[str, str] = field(default_factory=dict)
    writes_2xx: int = 0
    verified_endpoints: list[str] = field(default_factory=list)
    output_files: list[str] = field(default_factory=list)
    output_sizes: dict[str, int] = field(default_factory=dict)
    recent_actions: list[str] = field(default_factory=list)
    ocr_files: list[str] = field(default_factory=list)
    loaded_skills: list[str] = field(default_factory=list)
    known_forms: list[str] = field(default_factory=list)
    step: int = 0
    remaining_sec: int = 0
    has_web_or_gui: bool = False
    gui_actions: int = 0

    def __post_init__(self) -> None:
        self.pinned = {str(k): str(v)[:2000] for k, v in list(self.pinned.items())[:120]}
        self.verified_endpoints = list(dict.fromkeys(str(p) for p in self.verified_endpoints))[:24]
        self.output_files = sorted(set(str(p) for p in self.output_files))
        self.recent_actions = [str(v)[:300] for v in self.recent_actions[-12:]]
        self.ocr_files = list(dict.fromkeys(str(p) for p in self.ocr_files))
        self.loaded_skills = list(dict.fromkeys(str(v) for v in self.loaded_skills))
        self.known_forms = list(dict.fromkeys(str(f)[:160] for f in self.known_forms))[-12:]

    def render(self) -> str:
        header = f"writes_2xx={int(self.writes_2xx)} | pinned_count={len(self.pinned)}"
        if self.step or self.remaining_sec:
            header += f" | step={self.step} | remaining_sec={int(self.remaining_sec)}"
        if self.gui_actions > 0:
            header += f" | gui_actions={int(self.gui_actions)}"
        lines = ["[STATE CARD]", header]
        if self.pinned:
            lines.append("pinned:")
            for k, v in self.pinned.items():
                lines.append(f"- {k}: {v}")
        if self.verified_endpoints:
            lines.append("verified_endpoints=" + ", ".join(self.verified_endpoints))
        if self.known_forms:
            lines.append("known_forms=" + "; ".join(self.known_forms))
        if self.output_files:
            def _label(p: str) -> str:
                size = self.output_sizes.get(p) if self.output_sizes else None
                return f"{p} ({int(size)}B)" if size is not None else p
            lines.append("output_files=" + ", ".join(_label(p) for p in self.output_files))
        if (self.writes_2xx > 0 or self.gui_actions > 0) and self.output_files and 0 < self.remaining_sec <= 120:
            lines.append(
                f"reminder=SẮP HẾT GIỜ (còn {int(self.remaining_sec)}s, writes_2xx={int(self.writes_2xx)}, đã có output): "
                "kiểm tra DB/output khớp nhau rồi gọi finish() ngay, tránh ghi đè bằng script mới."
            )
        if self.ocr_files:
            lines.append("ocr_files=" + ", ".join(self.ocr_files))
        if self.recent_actions:
            lines.append("recent_actions:")
            for action in self.recent_actions:
                lines.append("- " + action)
        if self.loaded_skills:
            lines.append("loaded_skills=" + ", ".join(self.loaded_skills))
        if self.has_web_or_gui and self.writes_2xx == 0 and self.gui_actions == 0 and 0 < self.remaining_sec <= 180:
            lines.append(
                f"reminder=CHƯA GHI WEB/DB (writes_2xx=0, còn {int(self.remaining_sec)}s): "
                "ưu tiên thực hiện ghi/duyệt thực tế và lưu output rồi đọc lại xác minh."
            )
        return "\n".join(lines)


def estimate_tokens(messages: list[dict], tools: list[dict] | None = None) -> int:
    chars = 0
    for message in messages:
        content = message.get("content")
        if isinstance(content, str):
            chars += len(content)
        elif isinstance(content, list):
            for part in content:
                if not isinstance(part, dict):
                    continue
                if part.get("type") == "text":
                    chars += len(str(part.get("text") or ""))
                elif part.get("type") == "image_url":
                    chars += int(800 * 2.4)
        if message.get("tool_calls"):
            chars += len(json.dumps(message["tool_calls"], ensure_ascii=False))
    if tools:
        chars += len(json.dumps(tools, ensure_ascii=False))
    return int(chars / 2.4)


def strip_oldest_image(messages: list[dict]) -> bool:
    for message in messages:
        content = message.get("content")
        if not isinstance(content, list):
            continue
        for index, part in enumerate(content):
            if isinstance(part, dict) and part.get("type") == "image_url":
                del content[index]
                return True
    return False


def _copy_messages(messages: list[dict]) -> list[dict]:
    copied = []
    for message in messages:
        item = dict(message)
        if isinstance(item.get("content"), list):
            item["content"] = [dict(p) if isinstance(p, dict) else p for p in item["content"]]
        if isinstance(item.get("tool_calls"), list):
            new_calls = []
            for c in item["tool_calls"]:
                if isinstance(c, dict):
                    nc = dict(c)
                    if isinstance(nc.get("function"), dict):
                        nc["function"] = dict(nc["function"])
                    new_calls.append(nc)
                else:
                    new_calls.append(c)
            item["tool_calls"] = new_calls
        copied.append(item)
    return copied


def _content_text(message: dict) -> str:
    content = message.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(str(p.get("text") or "") for p in content
                          if isinstance(p, dict) and p.get("type") == "text")
    return ""


def _strip_old_images_keep_recent(messages: list[dict], keep: int = 1) -> int:
    positions = []
    for message in messages:
        content = message.get("content")
        if isinstance(content, list):
            positions.extend((message, i) for i, p in enumerate(content)
                             if isinstance(p, dict) and p.get("type") == "image_url")
    keep_ids = {(id(m), i) for m, i in positions[-keep:]}
    removed = 0
    for message in messages:
        content = message.get("content")
        if isinstance(content, list):
            for i in range(len(content) - 1, -1, -1):
                if (id(message), i) not in keep_ids and isinstance(content[i], dict) and content[i].get("type") == "image_url":
                    del content[i]
                    removed += 1
    return removed


def _compact_json(value: Any, limit: int = 300) -> str:
    try:
        text = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    except (TypeError, ValueError):
        text = str(value)
    return text if len(text) <= limit else text[:limit] + "..."


def _shrink_tool_call_args(raw_args: str, cap: int = 320) -> str:
    """Keep valid JSON while shrinking huge historical assistant tool_call payloads."""
    if len(raw_args) <= cap + 80:
        return raw_args
    marker = "\n...[đã rút gọn]...\n"
    head = cap // 2
    tail = max(16, cap - head - len(marker))
    try:
        parsed = json.loads(raw_args)
    except (json.JSONDecodeError, TypeError, ValueError):
        return raw_args[:head] + marker + raw_args[-tail:]
    if not isinstance(parsed, dict):
        return raw_args
    slim: dict[str, Any] = {}
    for k, v in parsed.items():
        if isinstance(v, str) and len(v) > cap:
            slim[k] = v[:head] + marker + v[-tail:]
        else:
            slim[k] = v
    return json.dumps(slim, ensure_ascii=False)


def _summarize_tool_output(content: str, limit: int = 1200) -> tuple[str, bool]:
    if len(content) <= limit:
        return content, False
    try:
        parsed = json.loads(content)
    except (json.JSONDecodeError, TypeError, ValueError):
        parsed = None

    if isinstance(parsed, dict):
        lines = ["dict", "top-level_keys=" + _compact_json(list(parsed.keys()), 500)]
        for key, value in parsed.items():
            if isinstance(value, (list, dict)):
                lines.append(f"{key}_length={len(value)}")
        shown_scalars = 0
        for key, value in parsed.items():
            if isinstance(value, (str, int, float, bool)) or value is None:
                lines.append(f"{key}=" + _compact_json(value))
                shown_scalars += 1
                if shown_scalars >= 8:
                    break
        summary = "\n".join(lines)
    elif isinstance(parsed, list):
        lines = [f"list len={len(parsed)}"]
        if parsed and isinstance(parsed[0], dict):
            lines.append("first_keys=" + _compact_json(list(parsed[0].keys()), 500))
        shown = parsed[:2] + ([parsed[-1]] if parsed and parsed[-1] not in parsed[:2] else [])
        lines.append("items=" + _compact_json(shown))
        errors = []
        for item in parsed:
            if not isinstance(item, dict):
                continue
            bad = item.get("ok") is False or (isinstance(item.get("status"), int) and item["status"] >= 400) or bool(item.get("error")) or bool(item.get("err"))
            if bad:
                errors.append(item)
            if len(errors) == 6:
                break
        if errors:
            lines.append("error_items=" + _compact_json(errors))
        summary = "\n".join(lines)
    else:
        summary = "\n".join(p for p in (content[:480].rstrip(), content[-360:].lstrip()) if p)

    removed = len(content) - len(summary)
    suffix = f"\n[đã tóm tắt gọn {removed} ký tự; bản đầy đủ ở /tmp/work/history.jsonl]"
    if len(summary) + len(suffix) > limit:
        summary = summary[:max(0, limit - len(suffix))].rstrip()
    return summary + suffix, True


def _identify_turns(messages: list[dict]) -> list[list[int]]:
    turns = []
    i = 0
    while i < len(messages):
        message = messages[i]
        if message.get("role") == "assistant":
            group = [i]
            i += 1
            while i < len(messages) and messages[i].get("role") == "tool":
                group.append(i)
                i += 1
            if i < len(messages) and messages[i].get("role") == "user":
                content = messages[i].get("content")
                if isinstance(content, list) and any(isinstance(p, dict) and p.get("type") == "image_url" for p in content):
                    group.append(i)
                    i += 1
            turns.append(group)
        else:
            turns.append([i])
            i += 1
    return turns


def compact_messages(
    messages: list[dict],
    *,
    max_tokens: int = 26000,
    keep_recent_turns: int = 6,
    protected_ocr_chars: int = 6000,
    tools: list[dict] | None = None,
    **legacy,
) -> tuple[list[dict], dict[str, int | str]]:
    if "keep_recent" in legacy:
        keep_recent_turns = int(legacy["keep_recent"])
    result = _copy_messages(messages)
    stats: dict[str, int | str] = {
        "original_tokens": estimate_tokens(result, tools),
        "compacted_tokens": 0,
        "stripped_images": _strip_old_images_keep_recent(result),
        "truncated_tool_outputs": 0,
        "shrunk_tool_args": 0,
        "dropped_messages": 0,
        "dropped_turns": 0,
        "dropped_preview": "",
        "inserted_marker": 0,
    }

    def base_protected_set(msgs: list[dict]) -> set[int]:
        guarded: set[int] = set()
        if len(msgs) > 0:
            guarded.add(0)
        if len(msgs) > 1:
            guarded.add(1)
        for index, message in enumerate(msgs):
            text = _content_text(message)
            low = text.lower()
            if message.get("role") == "user" and (
                "[skill:" in low or "[state card]" in low or "[pin" in low
                or "pinned=" in low or "[tóm tắt ngữ cảnh cũ" in low
                or "[ngữ cảnh cũ đã gọn" in low
            ):
                guarded.add(index)
            if message.get("role") == "tool" and len(text) <= protected_ocr_chars and "/tmp/work/ocr/" in text:
                guarded.add(index)
        return guarded

    turns = _identify_turns(result)
    base_protected = base_protected_set(result)

    removed_any = False
    first_removed_index: int | None = None
    preview_parts_all: list[str] = []
    total_dropped_messages = 0
    total_dropped_turns = 0

    # Progressive stepdown of the recent window: keep_recent_turns -> 4 -> 2,
    # never below 2 turns, never dropping 0/1/skill/state/pin/marker/small-OCR.
    for keep in (keep_recent_turns, 4, 2):
        if keep <= 0:
            continue
        turns = _identify_turns(result)
        protected = set(base_protected_set(result))
        if keep > 0:
            for turn in turns[-keep:]:
                protected.update(turn)
        recent_two = set()
        for turn in turns[-2:]:
            recent_two.update(turn)
        for index, message in enumerate(result):
            if index in base_protected or index in recent_two or message.get("role") != "assistant":
                continue
            tcs = message.get("tool_calls")
            if not isinstance(tcs, list):
                continue
            for tc in tcs:
                if not isinstance(tc, dict):
                    continue
                fn_obj = tc.get("function")
                if isinstance(fn_obj, dict) and isinstance(fn_obj.get("arguments"), str) and len(fn_obj["arguments"]) > 400:
                    shrunk = _shrink_tool_call_args(fn_obj["arguments"], cap=320)
                    if shrunk != fn_obj["arguments"]:
                        fn_obj["arguments"] = shrunk
                        stats["shrunk_tool_args"] = int(stats["shrunk_tool_args"]) + 1
        if estimate_tokens(result, tools) > max_tokens:
            for index, message in enumerate(result):
                if index in protected or message.get("role") != "tool":
                    continue
                content = _content_text(message)
                summary, changed = _summarize_tool_output(content)
                if changed:
                    message["content"] = summary
                    stats["truncated_tool_outputs"] = int(stats["truncated_tool_outputs"]) + 1
        if estimate_tokens(result, tools) > max_tokens:
            for index, message in enumerate(result):
                if index in base_protected or index in recent_two or message.get("role") != "tool":
                    continue
                content = _content_text(message)
                if len(content) > 2200:
                    summary, changed = _summarize_tool_output(content, limit=1400)
                    if changed:
                        message["content"] = summary
                        stats["truncated_tool_outputs"] = int(stats["truncated_tool_outputs"]) + 1
        if estimate_tokens(result, tools) <= max_tokens:
            break
        dropped_indices: set[int] = set()
        dropped_turns: list[list[int]] = []
        while estimate_tokens(result, tools) > max_tokens:
            remaining = [m for i, m in enumerate(result) if i not in dropped_indices]
            if estimate_tokens(remaining, tools) <= max_tokens:
                break
            found = None
            for turn in turns:
                if any(i in protected for i in turn):
                    continue
                if any(i in dropped_indices for i in turn):
                    continue
                found = turn
                break
            if found is None:
                break
            dropped_indices.update(found)
            dropped_turns.append(found)
        if not dropped_indices:
            continue  # nothing droppable at this window; try a smaller one
        preview_parts = []
        for turn in dropped_turns:
            for index in turn:
                text = _content_text(result[index])
                if text:
                    preview_parts.append(text)
        for index in sorted(dropped_indices, reverse=True):
            del result[index]
        if first_removed_index is None:
            first_removed_index = min(dropped_indices)
        preview_parts_all.extend(preview_parts)
        total_dropped_messages += len(dropped_indices)
        total_dropped_turns += len(dropped_turns)
        removed_any = True
        if estimate_tokens(result, tools) <= max_tokens:
            break

    if removed_any:
        preview = "\n".join(preview_parts_all)
        if len(preview) > 10000:
            preview = preview[:10000]
        insert_at = len(result) if first_removed_index is None else min(first_removed_index, len(result))
        marker = {"role": "user", "content":
                  f"[ngữ cảnh cũ đã gọn {total_dropped_turns} lượt; lịch sử đầy đủ tại /tmp/work/history.jsonl]"}
        result.insert(insert_at, marker)
        stats["dropped_messages"] = total_dropped_messages
        stats["dropped_turns"] = total_dropped_turns
        stats["dropped_preview"] = preview
        stats["inserted_marker"] = 1

    stats["compacted_tokens"] = estimate_tokens(result, tools)
    return result, stats


async def _call_flash_extract(
    client,
    model: str,
    system_prompt: str,
    user_text: str,
    *,
    max_tokens: int = 500,
    timeout_sec: float = 12.0,
) -> tuple[str, int, int, bool]:
    try:
        response = await asyncio.wait_for(
            client.chat.completions.create(
                model=model,
                messages=[
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_text},
                ],
                max_tokens=max_tokens,
                extra_body={"chat_template_kwargs": {"enable_thinking": False}},
            ),
            timeout=timeout_sec,
        )
        text = str(response.choices[0].message.content or "").strip()
        usage = getattr(response, "usage", None)
        return text, int(getattr(usage, "prompt_tokens", 0) or 0), int(getattr(usage, "completion_tokens", 0) or 0), False
    except (APIError, APITimeoutError, RateLimitError, asyncio.TimeoutError, OSError, ValueError, IndexError) as exc:
        return "", 0, 0, isinstance(exc, RateLimitError) or getattr(exc, "status_code", None) == 429


async def summarize_dropped_with_flash(
    client,
    model: str,
    dropped_preview: str,
    *,
    goal: str = "",
    state_summary: str = "",
    timeout_sec: float = 12.0,
) -> tuple[str, int, int, bool]:
    if not dropped_preview:
        return "", 0, 0, False
    prompt = (
        "Dựa vào mục tiêu và trạng thái hiện tại, chỉ TRÍCH NGUYÊN VĂN các dữ kiện quan trọng "
        "(quy tắc/ngoại lệ nghiệp vụ, con số, ngày tháng, ID, đường dẫn file, endpoint, mã HTTP, lỗi) "
        "từ các lượt cũ dưới đây; gắn nhãn nguồn/bước nếu có. "
        "TUYỆT ĐỐI không diễn giải lại số liệu/điều kiện, không suy đoán, không lặp mục đã có trong STATE CARD. "
        "Tối đa 10 gạch đầu dòng ngắn."
    )
    parts = []
    if goal.strip():
        parts.append("[MỤC TIÊU]\n" + goal.strip()[:400])
    if state_summary.strip():
        parts.append("[STATE CARD HIỆN TẠI]\n" + state_summary.strip()[:600])
    parts.append("[LƯỢT CŨ BỊ NÉN]\n" + dropped_preview)
    return await _call_flash_extract(client, model, prompt, "\n\n".join(parts), max_tokens=500, timeout_sec=timeout_sec)


async def filter_long_output_with_flash(
    client,
    model: str,
    tool_name: str,
    text: str,
    *,
    goal: str = "",
    min_len: int = 8000,
    timeout_sec: float = 10.0,
) -> tuple[str, int, int, bool]:
    if not text or len(text) <= min_len:
        return "", 0, 0, False
    if len(text) > 24000:
        text_for_flash = text[:12000] + "\n...[giữa đã lược khi lọc]...\n" + text[-12000:]
    else:
        text_for_flash = text
    # Khi min_len < 8000 (output >4000 chars lỗi): dùng prompt súc nhất chỉ trích root error/status, file/line, 1-line check hint
    if min_len < 8000:
        prompt = (
            "TRích xuất chính xác (không diễn giải, không tính toán, không suy đoán): "
            "1) Nguyên nhân gốc/các lỗi root, 2) File và dòng số liên quan, 3) 1 dòng kiểm tra gợi ý liên quan. "
            "DÒNG RA: [nguồn lỗi] <file:line> - <status/error> | [check gợi ý] <1 dòng khớp với tiêu chí>. "
            "Trích xuất verbatim từ nội dung đưa ra dưới đây."
        )
    else:
        prompt = (
            "Lọc đầu ra công cụ quá dài theo mục tiêu đề bài. Chỉ TRÍCH NGUYÊN VĂN các đoạn/dòng/khóa JSON "
            "liên quan trực tiếp (quy tắc, ngoại lệ, số lượng, bảng tổng, ID, endpoint, lỗi/HTTP status, đường dẫn). "
            "TUYỆT ĐỐI không diễn giải lại số liệu, không tự tính toán, không thêm suy đoán."
        )
    user_text = f"[MỤC TIÊU]\n{goal.strip()[:400]}\n\n[ĐẦU RA {tool_name} — {len(text)} ký tự]\n{text_for_flash}"
    return await _call_flash_extract(client, model, prompt, user_text, max_tokens=700, timeout_sec=timeout_sec)


def format_history_line(step: int, role: str, content: str) -> str:
    return json.dumps({"step": int(step), "role": role, "content": str(content)}, ensure_ascii=False)
