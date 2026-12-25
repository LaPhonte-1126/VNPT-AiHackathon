"""Closed-loop context manager driven by real API `usage.prompt_tokens`.

Targets the measured VNPT gateway latency knee (<12K prompt tokens) and compacts old
non-immutable tool outputs into compact typed receipts instead of blind mid-line slicing.
"""
from __future__ import annotations

import json
import re
from typing import Any

from .compaction import _compact_tool_output, _estimate_chars, _head_tail, _shrink_tool_call_args

# VNPT gateway measured knee: <12K tokens p50=5.33s vs 12-20K p50=11.39s.
TARGET_PROMPT_TOKENS = 11_000
_SAVED_PATH_RE = re.compile(r"(/tmp/work/(?:outputs|ocr|jobs)/[A-Za-z0-9._-]+)")
_EXIT_CODE_RE = re.compile(r"^exit_code=(-?\d+)")
_ERR_EXIT_RE = re.compile(r"\b(?:exit_code|rc)\s*=\s*-?[1-9]\d*\b", re.I)
_ERR_HTTP_RE = re.compile(
    r"(?:\bHTTP(?:/[\d.]+)?\s+(?:Error\s+)?[45]\d{2}\b|\bACT_HTTP_ERR\b|"
    r"['\"]?status['\"]?\s*[:=]\s*['\"]?(?:[45]\d{2}|error|fail(?:ed|ure)?)\b)",
    re.I,
)
_ERR_EXC_RE = re.compile(r"(?:\b[A-Z][A-Za-z0-9_]*(?:Error|Exception)\b|\b(?:Error|Exception)\s*:|\bBLOCKER\b)")
_ERR_TB_RE = re.compile(r"\bTraceback\s*\(most recent call last\)", re.I)


def extract_error_signatures(text: str, max_items: int = 2) -> list[str]:
    """Extract concise, deduplicated error lines (HTTP 4xx/5xx, Exception, exit_code!=0, status=error/fail, BLOCKER)."""
    cap = max(1, int(max_items))
    primary: list[str] = []
    fallback: list[str] = []
    seen: set[str] = set()
    for raw_ln in str(text or "").splitlines():
        ln = re.sub(r"\s+", " ", raw_ln).strip()
        if not ln:
            continue
        is_primary = bool(_ERR_EXIT_RE.search(ln) or _ERR_HTTP_RE.search(ln) or _ERR_EXC_RE.search(ln))
        is_fallback = (not is_primary) and bool(_ERR_TB_RE.search(ln))
        if not is_primary and not is_fallback:
            continue
        clipped = ln[:160]
        if clipped in seen:
            continue
        seen.add(clipped)
        if is_primary:
            primary.append(clipped)
            if len(primary) >= cap:
                break
        else:
            fallback.append(clipped)
    if len(primary) < cap and fallback:
        primary.extend(fallback[: cap - len(primary)])
    return primary[:cap]


def record_recent_error_sigs(
    buf: list[str],
    tool_name: str,
    text: str,
    *,
    max_entries: int = 4,
) -> None:
    """Append deduplicated short error signatures from failed/blocked tool calls into `buf`."""
    sigs = extract_error_signatures(text, max_items=2)
    if not sigs:
        for raw_ln in str(text or "").splitlines():
            ln = re.sub(r"\s+", " ", raw_ln).strip()
            if ln:
                if ln.startswith(("Lỗi ", "Lỗi:", "CHẶN ", "gui_desktop lỗi", "x11_gui lỗi", "OUTPUT BỊ CẮT")):
                    sigs = [ln[:140]]
                break
    if not sigs:
        return
    prefix = f"{tool_name}: " if tool_name else ""
    for sig in sigs:
        entry = (f"{prefix}{sig}" if prefix and not sig.startswith(prefix) else sig)[:150]
        if entry in buf:
            buf.remove(entry)
        buf.append(entry)
    limit = max(1, int(max_entries))
    if len(buf) > limit:
        del buf[:-limit]


class ContextBudget:
    """Closed-loop token pressure tracker fed by real API `usage.prompt_tokens`.

    Tracks `last_sent_chars` (the exact payload sent to the API) separately from
    `last_raw_chars` (unwindowed message history) so callers never subtract a
    windowed byte count from a raw message list.
    """

    def __init__(self, *, target_tokens: int = TARGET_PROMPT_TOKENS, chars_per_token: float = 3.6) -> None:
        self.target_tokens = max(2000, int(target_tokens))
        self.last_prompt_tokens: int = 0
        self.last_sent_chars: int = 0
        self.last_raw_chars: int = 0
        self.chars_per_token: float = float(chars_per_token)
        self.frozen_cutoff: int = 0

    def record_turn(self, sent_chars: int, prompt_tokens: int, raw_chars: int | None = None) -> None:
        """Record actual API usage and payload sizes in their own bases."""
        pt = int(prompt_tokens or 0)
        if pt <= 0:
            return
        self.last_prompt_tokens = pt
        sc = int(sent_chars or 0)
        if sc > 0:
            self.last_sent_chars = sc
            ratio = sc / float(pt)
            # Blend slowly, clamped to sane range for mixed Vietnamese/JSON/code prompts.
            ratio = max(1.8, min(6.0, ratio))
            self.chars_per_token = 0.6 * self.chars_per_token + 0.4 * ratio
        if raw_chars is not None and int(raw_chars) > 0:
            self.last_raw_chars = int(raw_chars)

    def update_usage(self, prompt_tokens: int, messages_chars: int = 0, raw_chars: int | None = None) -> None:
        """Backward-compatible alias for `record_turn`."""
        eff_raw = messages_chars if raw_chars is None and messages_chars > 0 else raw_chars
        self.record_turn(sent_chars=messages_chars, prompt_tokens=prompt_tokens, raw_chars=eff_raw)

    def estimate_tokens_for_chars(self, chars: int, *, basis: str = "sent") -> int:
        c = max(0, int(chars or 0))
        cpt = max(1.8, self.chars_per_token)
        ref_chars = self.last_raw_chars if basis == "raw" else self.last_sent_chars
        if self.last_prompt_tokens > 0 and ref_chars > 0:
            # Extrapolate strictly within the same basis (`raw` vs `raw`, `sent` vs `sent`).
            delta_chars = c - ref_chars
            est = self.last_prompt_tokens + int(delta_chars / cpt)
            return max(0, est)
        return max(0, int(c / cpt))

    def estimate_tokens(self, messages: list[dict[str, Any]], *, basis: str = "raw") -> int:
        return self.estimate_tokens_for_chars(_estimate_chars(messages), basis=basis)

    def pressure_chars(self, chars: int, basis: str = "sent") -> float:
        return self.estimate_tokens_for_chars(chars, basis=basis) / float(self.target_tokens)

    def pressure(self, messages: list[dict[str, Any]], *, basis: str = "raw") -> float:
        return self.pressure_chars(_estimate_chars(messages), basis=basis)

    def sent_pressure(self, sent_messages: list[dict[str, Any]]) -> float:
        return self.pressure_chars(_estimate_chars(sent_messages), basis="sent")


def _extract_target_from_args(tool_name: str, raw_args: str) -> str:
    try:
        args = json.loads(raw_args) if raw_args else {}
    except (ValueError, TypeError):
        return ""
    if not isinstance(args, dict):
        return ""
    for key in ("path", "save_as", "key", "job_id"):
        val = args.get(key)
        if val:
            return str(val)[:60]
    if args.get("paths") and isinstance(args["paths"], list):
        return f"{len(args['paths'])}p:{str(args['paths'][0])[:40]}"
    if args.get("command"):
        return re.sub(r"\s+", " ", str(args["command"]).strip())[:48]
    if args.get("actions") and isinstance(args["actions"], list):
        return f"actions[{len(args['actions'])}]"
    if args.get("action"):
        return str(args["action"])[:32]
    return tool_name


def format_typed_receipt(tool_name: str, raw_args: str, content: str, *, max_gist: int = 120) -> str:
    """Turn a bulky historical tool message into a structured compact receipt."""
    text = (content or "").strip()
    target = _extract_target_from_args(tool_name, raw_args)
    status = "OK"
    m_rc = _EXIT_CODE_RE.match(text)
    if m_rc:
        status = "OK" if m_rc.group(1) == "0" else f"ERR(rc={m_rc.group(1)})"
    elif any(tok in text[:180].lower() for tok in ("lỗi", "error", "traceback", "chặn", "exception")):
        status = "ERR"
    saved_m = _SAVED_PATH_RE.search(text)
    saved = f" | saved={saved_m.group(1)}" if saved_m else ""
    first_lines = [ln.strip() for ln in text.splitlines() if ln.strip() and not ln.startswith("exit_code=")]
    if status.startswith("ERR") and first_lines:
        gist = first_lines[-1][:max_gist]
    elif tool_name in ("exec_python", "run_bash") and first_lines:
        # Prefer final printed line (totals/status/summary) over verbose headers.
        gist = first_lines[-1][:max_gist]
    elif first_lines:
        gist = first_lines[0][:max_gist]
    else:
        gist = ""
    parts = [tool_name or "tool"]
    if target and target != tool_name:
        parts.append(target)
    parts.append(status)
    parts.append(f"len={len(text)}")
    head = " | ".join(parts)
    return f"[biên lai: {head}{saved}] {gist}".strip()


def _index_tool_calls(messages: list[dict[str, Any]]) -> dict[str, tuple[str, str]]:
    """Map tool_call_id -> (tool_name, raw_args) from assistant messages."""
    lookup: dict[str, tuple[str, str]] = {}
    for msg in messages:
        if msg.get("role") != "assistant":
            continue
        for tc in msg.get("tool_calls") or []:
            tid = tc.get("id")
            fn = tc.get("function") or {}
            if tid and isinstance(fn, dict):
                lookup[str(tid)] = (str(fn.get("name") or ""), str(fn.get("arguments") or ""))
    return lookup


def _latest_turn_start(messages: list[dict[str, Any]]) -> int:
    """Return the index where the most recent assistant/tool turn starts (clamped <= len-2)."""
    n = len(messages)
    if n <= 2:
        return n
    i = n - 1
    while i >= 2 and messages[i].get("role") == "user":
        i -= 1
    while i >= 2 and messages[i].get("role") == "tool":
        i -= 1
    if i >= 2 and messages[i].get("role") == "assistant":
        return min(n - 2, i)
    return n - 2


def _shrink_code_arg_stub(raw_args: str, cap: int = 280) -> str:
    """Collapse bulky exec_python/write_file/edit_file JSON args to a <= cap stub keeping save_as/path + first line."""
    if len(raw_args) <= cap:
        return raw_args
    try:
        parsed = json.loads(raw_args)
    except (ValueError, TypeError):
        return _head_tail(raw_args, cap, head_ratio=0.55)
    if not isinstance(parsed, dict):
        return _head_tail(raw_args, cap, head_ratio=0.55)
    stub: dict[str, Any] = {}
    for key in ("save_as", "path"):
        val = parsed.get(key)
        if isinstance(val, str) and val:
            stub[key] = val[:90]
    for key in ("code", "content", "new_str", "new_text", "old_str"):
        val = parsed.get(key)
        if isinstance(val, str) and val:
            first_ln = next((ln.strip() for ln in val.splitlines() if ln.strip()), "")
            stub[key] = f"{first_ln[:90]} ...[rút gọn {len(val)} ký tự]"
            break
    if not stub:
        return _shrink_tool_call_args(raw_args, cap=max(120, cap - 60))[:cap]
    out = json.dumps(stub, ensure_ascii=False)
    while len(out) > cap:
        k_max = max(
            (k for k, v in stub.items() if isinstance(v, str) and len(v) > 8),
            key=lambda k: len(stub[k]),
            default=None,
        )
        if not k_max:
            return _head_tail(raw_args, cap, head_ratio=0.55)
        drop = max(1, len(out) - cap)
        stub[k_max] = stub[k_max][:-drop]
        out = json.dumps(stub, ensure_ascii=False)
    return out


def _compact_recent_tool_output(content: str, *, preview_cap: int = 2600) -> str:
    """Collapse an oversized non-final tool message in `keep_recent` to head+tail + preserved error sigs + re-read hint."""
    saved_m = _SAVED_PATH_RE.search(content)
    hint_target = f"read_file('{saved_m.group(1)}')" if saved_m else "read_file/exec_python"
    err_sigs = extract_error_signatures(content, max_items=3)
    err_note = f"\n[LỖI GIỮ LẠI]: {' | '.join(err_sigs)}" if err_sigs else ""
    marker = (
        f"\n... [tool output cũ đã rút gọn, gốc {len(content)} ký tự; "
        f"cần chi tiết giữa thì gọi {hint_target}]{err_note} ...\n"
    )
    usable = max(200, preview_cap - len(marker))
    head_len = int(usable * 0.55)
    tail_len = usable - head_len
    return f"{content[:head_len]}{marker}{content[-tail_len:]}"


def compact_with_budget(
    messages: list[dict[str, Any]],
    budget: ContextBudget,
    *,
    immutable_indices: set[int] | None = None,
    pinned_indices: set[int] | None = None,
    noise_indices: set[int] | None = None,
    keep_images: int = 1,
    protect_last_image_msgs: int = 1,
    epoch_size: int = 4,
    recent_tool_cap: int = 3200,
) -> float:
    """Compact old tool turns into typed receipts based on real token pressure.

    Freezes compaction `cutoff` to epoch boundaries (multiples of `epoch_size`) while
    `pressure < 1.12` to preserve prefix KV-cache reuse, advancing immediately on spikes.
    Returns the measured/estimated pressure ratio before compaction.
    """
    immutable = immutable_indices or set()
    pinned = pinned_indices or set()
    noise = noise_indices or set()
    pressure = budget.pressure(messages)

    # Always drop stale images beyond `effective_keep` to protect the latency/token knee.
    effective_keep = max(keep_images, protect_last_image_msgs) if keep_images > 0 else 0
    image_positions = [
        idx
        for idx, msg in enumerate(messages)
        if msg.get("role") == "user"
        and isinstance(msg.get("content"), list)
        and any(part.get("type") == "image_url" for part in msg["content"])
    ]
    stale_image_idxs = set(image_positions[:-effective_keep]) if effective_keep > 0 else set(image_positions)
    for idx in stale_image_idxs:
        messages[idx]["content"] = [
            {"type": "text", "text": "[ảnh cũ đã rút gọn]"}
            if part.get("type") == "image_url"
            else part
            for part in messages[idx]["content"]
        ]

    if pressure < 0.78 and len(messages) <= 44:
        return pressure

    aggressive = pressure >= 1.25
    keep_recent = 6 if aggressive else 8
    raw_cutoff = max(2, len(messages) - keep_recent)
    step_epoch = max(1, int(epoch_size))
    if pressure >= 1.12:
        cutoff = raw_cutoff
        budget.frozen_cutoff = raw_cutoff
    else:
        epoch_cutoff = max(2, (raw_cutoff // step_epoch) * step_epoch)
        if budget.frozen_cutoff > raw_cutoff:
            budget.frozen_cutoff = raw_cutoff
        if epoch_cutoff > budget.frozen_cutoff:
            budget.frozen_cutoff = epoch_cutoff
        cutoff = max(2, min(raw_cutoff, budget.frozen_cutoff or epoch_cutoff))
    arg_cap = 220 if aggressive else 360
    tc_lookup = _index_tool_calls(messages)

    # Shrink bulky code/file payloads and oversized non-final tool outputs inside `keep_recent`
    # while keeping the latest turn completely intact so prompts stay below the 12K knee.
    recent_end = max(cutoff, _latest_turn_start(messages))
    for idx in range(cutoff, recent_end):
        if idx in immutable:
            continue
        msg = messages[idx]
        role = msg.get("role")
        if role == "assistant":
            for tc in msg.get("tool_calls") or []:
                fn = tc.get("function")
                if not isinstance(fn, dict) or not isinstance(fn.get("arguments"), str):
                    continue
                if fn.get("name") in ("exec_python", "write_file", "edit_file") and len(fn["arguments"]) > 600:
                    fn["arguments"] = _shrink_code_arg_stub(fn["arguments"], cap=280)
        elif role == "tool" and isinstance(msg.get("content"), str):
            content = msg["content"]
            if len(content) > recent_tool_cap and "[tool output cũ đã rút gọn" not in content:
                msg["content"] = _compact_recent_tool_output(content)

    for idx in range(2, cutoff):
        if idx in immutable:
            continue
        msg = messages[idx]
        role = msg.get("role")
        if role == "assistant":
            for tc in msg.get("tool_calls") or []:
                fn = tc.get("function")
                if isinstance(fn, dict) and isinstance(fn.get("arguments"), str):
                    if fn.get("name") == "pin_fact":
                        fn["arguments"] = '{"fact": "(đã ghim)"}'
                    elif fn.get("name") in ("exec_python", "write_file", "edit_file") and len(fn["arguments"]) > 600:
                        fn["arguments"] = _shrink_code_arg_stub(fn["arguments"], cap=280)
                    else:
                        fn["arguments"] = _shrink_tool_call_args(fn["arguments"], cap=arg_cap)
            content = msg.get("content")
            if isinstance(content, str) and len(content) > 280:
                msg["content"] = _head_tail(content, 280, head_ratio=0.45)
        elif role == "tool" and isinstance(msg.get("content"), str):
            content = msg["content"]
            if idx in pinned:
                cap = 1400 if aggressive else 2400
                if len(content) > cap:
                    msg["content"] = _compact_tool_output(content, cap, "pinned")
                continue
            # Normal and noise old tool outputs collapse to clean typed receipts.
            if content.startswith("[biên lai:"):
                continue
            if len(content) > (180 if idx in noise else 320):
                tid = str(msg.get("tool_call_id") or "")
                tname, rargs = tc_lookup.get(tid, ("", ""))
                msg["content"] = format_typed_receipt(tname, rargs, content)
    return pressure
