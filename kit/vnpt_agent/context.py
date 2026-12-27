"""Minimal, factual context card and bounded message compaction."""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any
@dataclass
class StateCard:
    pinned: dict[str, str] = field(default_factory=dict)
    writes_2xx: int = 0
    verified_endpoints: list[str] = field(default_factory=list)
    output_files: list[str] = field(default_factory=list)
    recent_actions: list[str] = field(default_factory=list)
    ocr_files: list[str] = field(default_factory=list)
    def __post_init__(self) -> None:
        self.pinned = {
            str(key): str(value)[:1200]
            for key, value in list(self.pinned.items())[:120]
        }
        self.verified_endpoints = list(dict.fromkeys(str(path) for path in self.verified_endpoints))[:12]
        self.output_files = sorted(set(str(path) for path in self.output_files))
        self.recent_actions = [str(line)[:300] for line in self.recent_actions[-8:]]
        self.ocr_files = list(dict.fromkeys(str(path) for path in self.ocr_files))
    def render(self) -> str:
        lines = [
            "[STATE CARD]",
            f"writes_2xx={int(self.writes_2xx)}",
        ]
        if self.pinned:
            pinned = "; ".join(f"{key}={value}" for key, value in self.pinned.items())
            lines.append(f"pinned={pinned}")
        if self.verified_endpoints:
            lines.append("verified_endpoints=" + ", ".join(self.verified_endpoints))
        if self.output_files:
            lines.append("output_files=" + ", ".join(self.output_files))
        if self.ocr_files:
            lines.append("ocr_files=" + ", ".join(self.ocr_files))
        if self.recent_actions:
            lines.append("recent_actions=" + " | ".join(self.recent_actions))
        return "\n".join(lines)
def estimate_tokens(messages: list[dict], tools: list[dict] | None = None) -> int:
    """Simple calibrated character estimate; images cost a fixed allowance."""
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
                    chars += int(800 * 3.2)
        tool_calls = message.get("tool_calls")
        if tool_calls:
            chars += len(json.dumps(tool_calls, ensure_ascii=False))
    if tools:
        chars += len(json.dumps(tools, ensure_ascii=False))
    return int(chars / 3.2)
def strip_oldest_image(messages: list[dict]) -> bool:
    """Remove one oldest image block as an emergency gateway image fallback."""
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
    copied: list[dict] = []
    for message in messages:
        item = dict(message)
        content = item.get("content")
        if isinstance(content, list):
            item["content"] = [
                dict(part) if isinstance(part, dict) else part
                for part in content
            ]
        if isinstance(item.get("tool_calls"), list):
            item["tool_calls"] = [
                dict(call) if isinstance(call, dict) else call
                for call in item["tool_calls"]
            ]
        copied.append(item)
    return copied
def _content_text(message: dict) -> str:
    content = message.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for part in content:
            if isinstance(part, dict) and part.get("type") == "text":
                parts.append(str(part.get("text") or ""))
        return "\n".join(parts)
    return ""
def _strip_old_images_keep_recent(messages: list[dict], keep: int = 2) -> int:
    positions: list[tuple[dict, int]] = []
    for message in messages:
        content = message.get("content")
        if isinstance(content, list):
            for index, part in enumerate(content):
                if isinstance(part, dict) and part.get("type") == "image_url":
                    positions.append((message, index))
    keep_positions = set(
        (id(message), index)
        for message, index in positions[-keep:]
    )
    remove_positions: dict[int, list[int]] = {}
    for message, index in positions:
        if (id(message), index) not in keep_positions:
            remove_positions.setdefault(id(message), []).append(index)
    removed = 0
    for message in messages:
        indices = remove_positions.get(id(message), [])
        content = message.get("content")
        if isinstance(content, list):
            for index in sorted(indices, reverse=True):
                if 0 <= index < len(content):
                    del content[index]
                    removed += 1
    return removed
def _truncate_tool_output(message: dict) -> bool:
    content = message.get("content")
    if not isinstance(content, str) or len(content) <= 1200:
        return False
    text = content
    removed = len(text) - 800
    message["content"] = (
        text[:500]
        + f"\n[đã rút gọn {removed} ký tự; bản đầy đủ ở /tmp/work/history.jsonl]"
        + text[-300:]
    )
    return True
def compact_messages(
    messages: list[dict],
    *,
    max_tokens: int = 26000,
    keep_recent: int = 6,
    protected_ocr_chars: int = 6000,
    tools: list[dict] | None = None,
) -> tuple[list[dict], dict[str, int]]:
    """Compact old context while preserving task, OCR, and tool-call structure."""
    result = _copy_messages(messages)
    original_tokens = estimate_tokens(result, tools)
    stats = {
        "original_tokens": original_tokens,
        "compacted_tokens": original_tokens,
        "stripped_images": 0,
        "truncated_tool_outputs": 0,
        "dropped_messages": 0,
        "inserted_marker": 0,
    }

    stats["stripped_images"] = _strip_old_images_keep_recent(result)

    for message in result:
        if message.get("role") == "tool" and _truncate_tool_output(message):
            stats["truncated_tool_outputs"] += 1

    protected = set()
    if len(result) > 0:
        protected.add(0)
    if len(result) > 1:
        protected.add(1)
    for index in range(max(0, len(result) - max(0, keep_recent)), len(result)):
        protected.add(index)
    for index, message in enumerate(result):
        pinned_text = _content_text(message).lower()
        if (
            message.get("role") == "user"
            and index not in (0, 1)
            and ("[state card]" in pinned_text or "[pin" in pinned_text or "pinned=" in pinned_text)
        ):
            protected.add(index)
        text = _content_text(message)
        if (
            message.get("role") == "tool"
            and len(text) <= protected_ocr_chars
            and "/tmp/work/ocr/" in text
        ):
            protected.add(index)

    paired = set()
    for index, message in enumerate(result):
        if message.get("role") == "assistant" and message.get("tool_calls"):
            paired.add(index)
            for next_index in range(index + 1, min(len(result), index + 16)):
                if result[next_index].get("role") == "tool":
                    paired.add(next_index)
                else:
                    break
        elif message.get("role") == "tool":
            for prior in range(index - 1, max(-1, index - 16), -1):
                prior_message = result[prior]
                if prior_message.get("role") == "assistant" and prior_message.get("tool_calls"):
                    paired.add(index)
                    paired.add(prior)
                    break

    protected.update(paired)
    if estimate_tokens(result, tools) > max_tokens:
        drop_indices = []
        for index in range(2, len(result)):
            if index in protected:
                continue
            drop_indices.append(index)
            if estimate_tokens(
                [message for i, message in enumerate(result) if i not in drop_indices],
                tools,
            ) <= max_tokens:
                break
        if drop_indices:
            drop_set = set(drop_indices)
            marker_index = min(drop_indices)
            result = [
                message
                for index, message in enumerate(result)
                if index not in drop_set
            ]
            marker = {
                "role": "user",
                "content": "[ngữ cảnh đã gọn; lịch sử đầy đủ tại /tmp/work/history.jsonl]",
            }
            insert_at = min(marker_index, len(result))
            result.insert(insert_at, marker)
            stats["inserted_marker"] = 1
            stats["dropped_messages"] = len(drop_indices)

    stats["compacted_tokens"] = estimate_tokens(result, tools)
    return result, stats


def format_history_line(step: int, role: str, content: str) -> str:
    """Serialize one transcript entry as a compact JSONL line."""
    return json.dumps(
        {"step": int(step), "role": role, "content": str(content)},
        ensure_ascii=False,
    )
