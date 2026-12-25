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


class ContextBudget:
    """Closed-loop token pressure tracker fed by real API `usage.prompt_tokens`."""

    def __init__(self, *, target_tokens: int = TARGET_PROMPT_TOKENS, chars_per_token: float = 3.6) -> None:
        self.target_tokens = max(2000, int(target_tokens))
        self._last_prompt_tokens: int = 0
        self._last_est_chars: int = 0
        self._chars_per_token: float = float(chars_per_token)

    def update_usage(self, prompt_tokens: int, messages_chars: int = 0) -> None:
        """Calibrate estimate from real API `usage.prompt_tokens` after each call."""
        pt = int(prompt_tokens or 0)
        if pt <= 0:
            return
        self._last_prompt_tokens = pt
        if messages_chars > 0:
            self._last_est_chars = messages_chars
            ratio = messages_chars / float(pt)
            # Blend slowly, clamped to sane range for mixed Vietnamese/JSON/code prompts.
            ratio = max(1.8, min(6.0, ratio))
            self._chars_per_token = 0.6 * self._chars_per_token + 0.4 * ratio

    def estimate_tokens(self, messages: list[dict[str, Any]]) -> int:
        chars = _estimate_chars(messages)
        if self._last_prompt_tokens > 0 and self._last_est_chars > 0:
            # Extrapolate delta from last measured API prompt token count.
            delta_chars = chars - self._last_est_chars
            est = self._last_prompt_tokens + int(delta_chars / max(1.8, self._chars_per_token))
            return max(0, est)
        return max(0, int(chars / max(1.8, self._chars_per_token)))

    def pressure(self, messages: list[dict[str, Any]]) -> float:
        return self.estimate_tokens(messages) / float(self.target_tokens)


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


def compact_with_budget(
    messages: list[dict[str, Any]],
    budget: ContextBudget,
    *,
    immutable_indices: set[int] | None = None,
    pinned_indices: set[int] | None = None,
    noise_indices: set[int] | None = None,
    keep_images: int = 1,
    protect_last_image_msgs: int = 1,
) -> float:
    """Compact old tool turns into typed receipts based on real token pressure.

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

    if pressure < 0.90 and len(messages) <= 44:
        return pressure

    aggressive = pressure >= 1.25
    keep_recent = 6 if aggressive else 8
    cutoff = max(2, len(messages) - keep_recent)
    arg_cap = 220 if aggressive else 360
    tc_lookup = _index_tool_calls(messages)

    # Shrink bulky code/file payloads in recent assistant turns too (except the latest assistant turn)
    # so repeated exec_python/write_file rewrites (8-11 KB each) cannot push prompts past the 12K knee.
    recent_arg_end = max(cutoff, len(messages) - 2)
    recent_arg_cap = 320 if pressure >= 1.10 else 520
    for idx in range(cutoff, recent_arg_end):
        if idx in immutable:
            continue
        msg = messages[idx]
        if msg.get("role") != "assistant":
            continue
        for tc in msg.get("tool_calls") or []:
            fn = tc.get("function")
            if not isinstance(fn, dict) or not isinstance(fn.get("arguments"), str):
                continue
            if fn.get("name") in ("exec_python", "write_file", "edit_file") and len(fn["arguments"]) > 900:
                fn["arguments"] = _shrink_tool_call_args(fn["arguments"], cap=recent_arg_cap)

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
