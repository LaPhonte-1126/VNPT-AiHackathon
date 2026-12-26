"""Message compaction, windowing, and image/MIME utilities."""
from __future__ import annotations

import json
import re
from html import unescape
from typing import Any

from .config import (
    API_ERR_OUT_RE,
    MAX_TOOL_OUT_CHARS,
)

def _is_soft_api_error(rc: int, text: str) -> bool:
    if rc != 0:
        return False
    s = text.strip()
    return 0 < len(s) <= 800 and bool(API_ERR_OUT_RE.search(s))


def _truncate(text: str, limit: int = MAX_TOOL_OUT_CHARS) -> str:
    if len(text) <= limit:
        return text
    head = limit // 2
    tail = limit - head - 140
    return f"{text[:head]}\n... [truncated {len(text) - limit} chars] ...\n{text[-tail:]}"


def _pick_models(raw: str | None, fallback: str | None) -> dict[str, str]:
    items = [m.strip() for m in (raw or "").split(",") if m.strip()]
    if not items and fallback:
        items = [fallback.split("/", 1)[-1] if fallback.startswith("openai/") else fallback]
    if not items:
        raise RuntimeError("No VNPTAI_MODELS configured in environment.")
    first = items[0]
    return {
        "flash": next((m for m in items if "flash" in m.lower()), first),
        "swift": next((m for m in items if "swift" in m.lower()), first),
        "pro": next((m for m in items if "pro" in m.lower()), first),
    }


def _estimate_chars(messages: list[dict[str, Any]]) -> int:
    total = 0
    for msg in messages:
        content = msg.get("content")
        if isinstance(content, str):
            total += len(content)
        elif isinstance(content, list):
            for part in content:
                if part.get("type") == "text":
                    total += len(part.get("text") or "")
                elif part.get("type") == "image_url":
                    total += 6000
        if msg.get("tool_calls"):
            total += len(json.dumps(msg["tool_calls"], ensure_ascii=False))
    return total


IMPORTANT_LINE_RE = re.compile(
    r"(hiệu lực|áp dụng|loại trừ|ngoại lệ|không tính|đã hủy|hoàn tiền|chiết khấu|giảm giá|"
    r"lưu ý|tổng\b|tổng cộng|kết quả|thành công|thất bại|lỗi|error|warning|exception|chênh lệch|"
    r"\b\d{1,2}/\d{1,2}/\d{2,4}\b|\b\d{4}-\d{2}-\d{2}\b|\d+(?:[.,]\d+)?%|"
    r"\b\d{1,3}(?:[.,]\d{3})+(?:\s*(?:vnd|vnđ|đ|usd|€|\$))?|"
    r"http/\d|status|csrf|<form|<input|/api/|m=\w+|"
    r"total_lines=|sheet|header|columns|encoding|bảng mã|tcvn|vni|cp1258|"
    r"\b[A-Za-z]{2,5}[-_]\d{2,}\b|\b[A-Z]{2,4}\d{3,}\b)",
    re.IGNORECASE,
)


def summarize_structured_output(text: str, *, cap: int = 3600, saved_path: str = "") -> str:
    """Summarize large structured tool output while retaining its useful shape."""
    if len(text) <= cap:
        return text
    cap = max(1, int(cap))
    lines = text.splitlines()
    exit_match = re.search(r"(?m)^exit_code=.*$", text)
    prefix = exit_match.group(0) + "\n" if exit_match else ""
    body = text
    if exit_match:
        body = text[:exit_match.start()] + text[exit_match.end():]
        body = body.lstrip("\r\n")
    pointer = f"\nsource={saved_path}" if saved_path else ""
    summary = ""
    candidate = body.strip()
    try:
        payload = candidate
        if payload.startswith("exit_code=0\n"):
            payload = payload.split("\n", 1)[1]
        if payload.startswith(("{", "[")):
            data = json.loads(payload)
            roots = data if isinstance(data, list) else [data]
            top_keys = list(data)[:30] if isinstance(data, dict) else []
            pagination = {}
            objects = list(roots[:20])
            for _ in range(3):
                nested = []
                for root in objects:
                    if isinstance(root, dict):
                        pagination.update({k: root[k] for k in (
                            "total", "count", "page", "pages", "limit", "per_page", "offset",
                            "next", "next_cursor", "cursor", "previous", "prev", "has_more",
                            "has_next", "total_pages",
                        ) if k in root})
                        nested.extend(v for v in root.values() if isinstance(v, (dict, list)))
                    elif isinstance(root, list):
                        nested.extend(v for v in root[:20] if isinstance(v, (dict, list)))
                objects = nested[:60]
            records = data if isinstance(data, list) else []
            if not records and isinstance(data, dict):
                queue = list(data.values())
                depth = 0
                while queue and not records and depth < 3:
                    next_queue = []
                    for value in queue:
                        if isinstance(value, list):
                            records = value
                            break
                        if isinstance(value, dict):
                            next_queue.extend(value.values())
                    queue = next_queue
                    depth += 1
            sample = records[:2] if isinstance(records, list) else []
            item_keys = sorted({str(k) for row in records[:20] if isinstance(row, dict) for k in row}) if isinstance(records, list) else []
            summary = f"JSON top_keys={top_keys}; count={len(records) if isinstance(records, list) else len(roots)}; pagination={pagination}; item_keys={item_keys}; samples={json.dumps(sample, ensure_ascii=False, separators=(',', ':'))}"
    except (ValueError, TypeError):
        pass
    if not summary and re.search(r"<form\b|<table\b|<html\b|<!doctype", body, re.I):
        title_m = re.search(r"<title\b[^>]*>(.*?)</title\s*>", body, re.I | re.S)
        forms = []
        for attrs, inner in re.findall(r"<form\b([^>]*)>(.*?)</form\s*>", body, re.I | re.S):
            method = re.search(r"\bmethod\s*=\s*['\"]?([^\s'\">]+)", attrs, re.I)
            action = re.search(r"\baction\s*=\s*['\"]?([^\s'\">]+)", attrs, re.I)
            names = [quoted or bare for quoted, bare in re.findall(
                r"\bname\s*=\s*(?:['\"]([^'\"]+)['\"]|([^\s/>]+))", inner, re.I
            )]
            forms.append({"method": method.group(1) if method else "GET", "action": action.group(1) if action else "", "fields": list(dict.fromkeys(names))})
        forms = list({json.dumps(item, ensure_ascii=False, sort_keys=True): item for item in forms}.values())[:12]
        headers = [re.sub(r"<[^>]+>", "", unescape(x)).strip() for x in re.findall(r"<th\b[^>]*>(.*?)</th\s*>", body, re.I | re.S)]
        paths = list(dict.fromkeys(re.findall(r"(?:/api/|https?://)[A-Za-z0-9_./?=&%-]+", body)))[:12]
        cleaned = re.sub(r"<[^>]+>", " ", body)
        preview = re.sub(r"\s+", " ", unescape(cleaned)).strip()[:700]
        summary = f"HTML title={unescape(title_m.group(1)).strip() if title_m else ''}; forms={forms}; headers={headers[:30]}; paths={paths}; preview={preview}"
    if not summary and len(lines) >= 15:
        picked = []
        for line in lines:
            clean = line.strip()
            if clean and IMPORTANT_LINE_RE.search(clean) and clean not in picked:
                picked.append(clean[:240])
        body_lines = lines[1:] if prefix else lines
        summary = "\n".join([*body_lines[:4], f"[total_lines={len(lines)}]", *picked[:6], *body_lines[-4:]])
    if not summary:
        high = list(dict.fromkeys(ln.strip()[:240] for ln in lines if ln.strip() and IMPORTANT_LINE_RE.search(ln)))
        summary = "\n".join([*high[:10], _head_tail(body, max(200, cap // 2))])
    room = max(0, cap - len(prefix) - len(pointer))
    if len(summary) > room:
        marker = "...[summary clipped]..."
        summary = summary[:max(0, room - len(marker))] + (marker if room >= len(marker) else "")
    return prefix + summary + pointer


def _head_tail(text: str, cap: int, head_ratio: float = 0.45) -> str:
    if len(text) <= cap:
        return text
    marker_len = 36
    usable = max(40, cap - marker_len)
    head_len = max(16, int(usable * head_ratio))
    tail_len = max(16, usable - head_len)
    omitted = len(text) - head_len - tail_len
    if omitted <= 0:
        return text
    return f"{text[:head_len]}\n... [đã bỏ {omitted} ký tự] ...\n{text[-tail_len:]}"


def _compact_tool_output(content: str, cap: int, tier: str) -> str:
    """Compact old tool output without losing error lines, totals, or rule clauses."""
    if len(content) <= cap:
        return content
    if tier == "noise":
        lines = content.splitlines()
        first = lines[0][:80] if lines and lines[0].startswith("exit_code=") else ""
        if first:
            tail_budget = max(40, cap - len(first) - 32)
            tail = content[-tail_budget:]
            omitted = len(content) - len(first) - len(tail)
            if omitted > 0:
                return f"{first}\n... [đã bỏ {omitted} ký tự] ...\n{tail}"
        return _head_tail(content, cap, head_ratio=0.15)
    if tier == "pinned":
        head_budget = int(cap * 0.25)
        tail_budget = int(cap * 0.35)
        mid_budget = max(0, cap - head_budget - tail_budget - 60)
        head = content[:head_budget]
        tail = content[-tail_budget:]
        middle = content[head_budget: max(head_budget, len(content) - tail_budget)]
        matches: list[str] = []
        for raw_ln in middle.splitlines():
            ln = raw_ln.strip()
            if ln and IMPORTANT_LINE_RE.search(ln):
                matches.append(ln)
        if matches:
            # Sample from both early-middle and late-middle so later clauses aren't starved
            picked_head: list[str] = []
            picked_tail: list[str] = []
            head_cap = mid_budget // 2
            tail_cap = mid_budget - head_cap
            uh = 0
            ut = 0
            i, j = 0, len(matches) - 1
            while i <= j and (uh + len(matches[i]) + 1 <= head_cap or ut + len(matches[j]) + 1 <= tail_cap):
                advanced = False
                if i <= j and uh + len(matches[i]) + 1 <= head_cap:
                    picked_head.append(matches[i])
                    uh += len(matches[i]) + 1
                    i += 1
                    advanced = True
                if i <= j and ut + len(matches[j]) + 1 <= tail_cap:
                    picked_tail.append(matches[j])
                    ut += len(matches[j]) + 1
                    j -= 1
                    advanced = True
                if not advanced:
                    break
            picked = picked_head + list(reversed(picked_tail))
            if picked:
                mid_block = "\n".join(picked)
                return f"{head}\n... [các dòng quan trọng ở giữa] ...\n{mid_block}\n... [phần cuối] ...\n{tail}"
        return _head_tail(content, cap, head_ratio=0.4)
    return _head_tail(content, cap, head_ratio=0.45)


def _shrink_tool_call_args(raw_args: str, cap: int = 280) -> str:
    """Keep valid JSON while shrinking huge historical assistant script/file payloads."""
    if len(raw_args) <= cap + 80:
        return raw_args
    try:
        parsed = json.loads(raw_args)
    except (ValueError, TypeError):
        return _head_tail(raw_args, cap, head_ratio=0.35)
    if not isinstance(parsed, dict):
        return raw_args
    slim: dict[str, Any] = {}
    for k, v in parsed.items():
        if isinstance(v, str) and len(v) > cap:
            slim[k] = _head_tail(v, cap, head_ratio=0.35)
        else:
            slim[k] = v
    return json.dumps(slim, ensure_ascii=False)


# DEPRECATED: kept temporarily for legacy caller in agent.py (will be migrated in Phase B).
def _compact_messages(
    messages: list[dict[str, Any]],
    *,
    aggressive: bool = False,
    pinned_indices: set[int] | None = None,
    immutable_indices: set[int] | None = None,
    noise_indices: set[int] | None = None,
    keep_images: int = 1,
    protect_last_image_msgs: int = 1,
) -> None:
    """4-tier deterministic compaction (0 extra tokens):
    - Tier 0 (immutable_indices): active pin_fact entries -> never shrunk unless extreme (>2000 chars).
    - Tier 1 (pinned_indices): policy/PDF/schema & completed write/POST calls -> gentle cap (2800 / 1200).
    - Tier 2 (recent window): last 10 (normal) or 5 (aggressive) messages kept verbatim;
      images capped to `max(keep_images, protect_last_image_msgs)` newest across history (0 if keep_images <= 0).
    - Tier 3 (noise_indices): failed/truncated/recon commands -> aggressively shrunk to 240 chars.
    - Old assistant tool_calls (long inline Python/file bodies) are slimmed to valid compact JSON.
    """
    pinned = pinned_indices or set()
    immutable = immutable_indices or set()
    noise = noise_indices or set()

    # Keep only the newest `effective_keep` image_url messages across history (protecting multi-image turns).
    effective_keep = max(keep_images, protect_last_image_msgs) if keep_images > 0 else 0
    image_positions: list[int] = []
    for idx, msg in enumerate(messages):
        content = msg.get("content")
        if msg.get("role") == "user" and isinstance(content, list):
            if any(part.get("type") == "image_url" for part in content):
                image_positions.append(idx)
    stale_image_idxs = set(image_positions[:-effective_keep]) if effective_keep > 0 else set(image_positions)
    for idx in stale_image_idxs:
        content = messages[idx]["content"]
        messages[idx]["content"] = [
            {"type": "text", "text": "[ảnh cũ đã rút gọn để tiết kiệm ngữ cảnh]"}
            if part.get("type") == "image_url"
            else part
            for part in content
        ]

    keep_recent = 5 if aggressive else 7
    cutoff = max(2, len(messages) - keep_recent)
    arg_cap = 200 if aggressive else 360
    for idx in range(2, cutoff):
        if idx in immutable:
            msg = messages[idx]
            content = msg.get("content")
            if msg.get("role") == "tool" and isinstance(content, str) and len(content) > 2000:
                msg["content"] = content[:2000] + f"\n... [output cũ đã nén, gốc {len(content)} ký tự]"
            continue
        msg = messages[idx]
        role = msg.get("role")
        if role == "assistant":
            tcs = msg.get("tool_calls")
            if isinstance(tcs, list):
                for tc in tcs:
                    fn = tc.get("function")
                    if isinstance(fn, dict) and isinstance(fn.get("arguments"), str):
                        if fn.get("name") == "pin_fact":
                            fn["arguments"] = '{"fact": "(đã ghim)"}'
                        else:
                            fn["arguments"] = _shrink_tool_call_args(fn["arguments"], cap=arg_cap)
            content = msg.get("content")
            if isinstance(content, str) and len(content) > 300:
                msg["content"] = _head_tail(content, 300, head_ratio=0.45)
        elif role == "tool" and isinstance(msg.get("content"), str):
            content = msg["content"]
            if idx in noise:
                cap, tier = 240, "noise"
            elif idx in pinned:
                cap, tier = (2200 if aggressive else 3000), "pinned"
            else:
                cap, tier = (240 if aggressive else 520), "normal"
            if len(content) > cap:
                msg["content"] = _compact_tool_output(content, cap, tier)


def _copy_message_shallow(msg: dict[str, Any]) -> dict[str, Any]:
    """Copy a message dict (plus tool_calls/function dicts and content list) so compaction cannot mutate originals."""
    copied = dict(msg)
    tcs = msg.get("tool_calls")
    if isinstance(tcs, list):
        copied["tool_calls"] = [
            {**tc, "function": dict(tc["function"])}
            if isinstance(tc, dict) and isinstance(tc.get("function"), dict)
            else (dict(tc) if isinstance(tc, dict) else tc)
            for tc in tcs
        ]
    if isinstance(msg.get("content"), list):
        copied["content"] = list(msg["content"])
    return copied


def _build_windowed_messages(
    messages: list[dict[str, Any]],
    *,
    immutable_indices: set[int],
    pinned_indices: set[int],
    ledger: list[str] | None = None,
    max_messages: int = 40,
    keep_recent_turns: int = 6,
    max_pinned_tool_msgs: int = 12,
    force_by_pressure: bool = False,
    max_chars: int = 0,
) -> list[dict[str, Any]]:
    """Build a bounded-size view of `messages` keeping tool_call/tool pairs intact.

    Triggers when `len(messages) > max_messages`, `force_by_pressure=True`, or
    `max_chars > 0` and estimated chars exceed `max_chars`.
    Never mutates `messages`, so index sets stay valid across steps.
    """
    n = len(messages)
    over_chars = max_chars > 0 and _estimate_chars(messages) > max_chars
    if not force_by_pressure and not over_chars and n <= max_messages:
        return messages

    groups: list[list[int]] = []
    i = 0
    while i < n:
        msg = messages[i]
        if msg.get("role") == "assistant" and msg.get("tool_calls"):
            grp = [i]
            j = i + 1
            while j < n and messages[j].get("role") == "tool":
                grp.append(j)
                j += 1
            groups.append(grp)
            i = j
        else:
            groups.append([i])
            i += 1

    keep_group_idxs: set[int] = set()
    for gi, grp in enumerate(groups):
        if any(idx < 2 for idx in grp):
            keep_group_idxs.add(gi)
    for gi in range(max(0, len(groups) - keep_recent_turns), len(groups)):
        keep_group_idxs.add(gi)
    for gi, grp in enumerate(groups):
        if any(idx in immutable_indices for idx in grp):
            keep_group_idxs.add(gi)
    pinned_kept = 0
    for gi in range(len(groups) - 1, -1, -1):
        if gi in keep_group_idxs:
            continue
        if any(idx in pinned_indices for idx in groups[gi]):
            keep_group_idxs.add(gi)
            pinned_kept += 1
            if pinned_kept >= max_pinned_tool_msgs:
                break

    out: list[dict[str, Any]] = []
    dropped = 0
    for gi, grp in enumerate(groups):
        if gi in keep_group_idxs:
            for idx in grp:
                out.append(_copy_message_shallow(messages[idx]))
        else:
            dropped += len(grp)
    if dropped > 0 and len(out) >= 2:
        # Keep the mid-history marker static so earlier prefix tokens stay cache-friendly;
        # the dynamic action ledger is appended at the tail inside transient_parts.
        marker = {
            "role": "user",
            "content": (
                "[Đã rút gọn bớt lịch sử cũ để giữ ngữ cảnh gọn; quy tắc đã ghim và chỉ mục tệp vẫn giữ nguyên. "
                "Nếu cần tra lại chi tiết bước cũ, dùng read_file('/tmp/work/history.jsonl', query='...').]"
            ),
        }
        out.insert(2, marker)
    return out


def _strip_last_image(messages: list[dict[str, Any]]) -> bool:
    for msg in reversed(messages):
        content = msg.get("content")
        if isinstance(content, list) and any(pt.get("type") == "image_url" for pt in content):
            msg["content"] = [
                {"type": "text", "text": "[ảnh lỗi đã tự loại bỏ để tiếp tục]"}
                if pt.get("type") == "image_url"
                else pt
                for pt in content
            ]
            return True
    return False
