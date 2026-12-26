"""Closed-loop context manager driven by real API `usage.prompt_tokens`.

Targets the measured VNPT gateway latency knee (<12K prompt tokens) and compacts old
non-immutable tool outputs into compact typed receipts instead of blind mid-line slicing.
"""
from __future__ import annotations

import json
import os
import re
from typing import Any

from .compaction import _compact_tool_output, _estimate_chars, _head_tail, _shrink_tool_call_args, summarize_structured_output

# VNPT gateway measured knee: <12K tokens p50=5.33s vs 12-20K p50=11.39s.
TARGET_PROMPT_TOKENS = max(6_000, int(os.environ.get("VNPT_TARGET_PROMPT_TOKENS", "11000") or "11000"))
_SAVED_PATH_RE = re.compile(r"(/tmp/work/(?:outputs|ocr|jobs)/[A-Za-z0-9._-]+)")
_RECEIPT_SAVED_PATH_RE = re.compile(r"(/tmp/work/[A-Za-z0-9._/-]+)")
_RECEIPT_SIGNAL_RE = re.compile(
    r"\b(?:HTTP|status|20\d|40\d|50\d|total|count|pages|rows|keys|fields|csrf|error|traceback|"
    r"exception|assert|saved|written|ok=|db|ids?|schema)\b",
    re.I,
)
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


RECEIPT_STAT_KEYS: tuple[str, ...] = (
    "candidates", "emitted", "skip_authoritative", "skip_newest", "skip_ocr", "skip_short", "skip_tool", "skip_failed",
)
_RECEIPT_PREFIXES = ("[biên lai:", "[tổng hợp ", "[đã gộp]")


def new_receipt_stats() -> dict[str, int]:
    """Zeroed per-call receipt decision counters (observability only; never alters compaction)."""
    return dict.fromkeys(RECEIPT_STAT_KEYS, 0)


def _bump(stats: dict[str, int], *keys: str) -> None:
    for k in keys:
        stats[k] += 1


def prompt_role_chars(messages: list[dict[str, Any]], tools: list[dict[str, Any]] | None = None) -> dict[str, int]:
    """Outbound prompt size by role (lengths/counts only, never message contents)."""
    out = {"system": 0, "user": 0, "assistant": 0, "tool": 0, "tool_schema": 0, "n_images": 0}
    for msg in messages:
        role = str(msg.get("role") or "")
        if role in ("system", "user", "assistant", "tool"):
            out[role] += _estimate_chars([msg])
        content = msg.get("content")
        if isinstance(content, list):
            out["n_images"] += sum(1 for part in content if isinstance(part, dict) and part.get("type") == "image_url")
    if tools:
        out["tool_schema"] = len(json.dumps(tools, ensure_ascii=False))
    return out


class ContextBudget:
    """Closed-loop token pressure tracker fed by real API `usage.prompt_tokens`.

    Tracks `last_sent_chars` (the exact payload sent to the API) separately from
    `last_raw_chars` (unwindowed message history) so callers never subtract a
    windowed byte count from a raw message list.
    """

    def __init__(self, *, target_tokens: int = TARGET_PROMPT_TOKENS, chars_per_token: float = 2.7) -> None:
        self.target_tokens = max(2000, int(target_tokens))
        self.last_prompt_tokens: int = 0
        self.last_sent_chars: int = 0
        self.last_raw_chars: int = 0
        self.sent_cpt: float = float(chars_per_token)
        self.raw_cpt: float = float(chars_per_token)
        self.frozen_cutoff: int = 0
        self.last_rollup_count: int = 0
        self.last_compacted_chars: int = 0
        self.last_receipt_stats: dict[str, int] = new_receipt_stats()

    @property
    def chars_per_token(self) -> float:
        return self.sent_cpt

    @chars_per_token.setter
    def chars_per_token(self, value: float) -> None:
        v = float(value)
        self.sent_cpt = v
        self.raw_cpt = v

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
            self.sent_cpt = 0.6 * self.sent_cpt + 0.4 * ratio
        if raw_chars is not None and int(raw_chars) > 0:
            self.last_raw_chars = int(raw_chars)
            if sc > 0 and self.last_raw_chars == sc:
                self.raw_cpt = 0.6 * self.raw_cpt + 0.4 * max(1.8, min(6.0, sc / float(pt)))

    def update_usage(self, prompt_tokens: int, messages_chars: int = 0, raw_chars: int | None = None) -> None:
        """Backward-compatible alias for `record_turn`."""
        eff_raw = messages_chars if raw_chars is None and messages_chars > 0 else raw_chars
        self.record_turn(sent_chars=messages_chars, prompt_tokens=prompt_tokens, raw_chars=eff_raw)

    def estimate_tokens_for_chars(self, chars: int, *, basis: str = "sent") -> int:
        c = max(0, int(chars or 0))
        if basis == "raw":
            rcpt = max(1.8, self.raw_cpt)
            if self.last_prompt_tokens > 0 and self.last_raw_chars > 0 and self.last_raw_chars == self.last_sent_chars:
                return max(0, self.last_prompt_tokens + int((c - self.last_raw_chars) / rcpt))
            return max(0, int(c / rcpt))
        cpt = max(1.8, self.sent_cpt)
        if self.last_prompt_tokens > 0 and self.last_sent_chars > 0:
            est = self.last_prompt_tokens + int((c - self.last_sent_chars) / cpt)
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


def format_typed_receipt(tool_name: str, raw_args: str, content: str, *, max_gist: int = 260) -> str:
    """Turn a bulky historical tool message into a structured compact receipt."""
    text = (content or "").strip()
    target = _extract_target_from_args(tool_name, raw_args)
    status = "OK"
    m_rc = _EXIT_CODE_RE.match(text)
    if m_rc:
        status = "OK" if m_rc.group(1) == "0" else f"ERR(rc={m_rc.group(1)})"
    elif any(tok in text[:180].lower() for tok in ("lỗi", "error", "traceback", "chặn", "exception")):
        status = "ERR"
    saved_m = _RECEIPT_SAVED_PATH_RE.search(text)
    saved = f" | saved={saved_m.group(1)}" if saved_m else ""
    lines = [ln.strip() for ln in text.splitlines() if ln.strip() and not ln.startswith("exit_code=")]
    if tool_name in ("exec_python", "run_bash") and lines:
        final_line = lines[-1]
        signal_lines = [ln for ln in lines if _RECEIPT_SIGNAL_RE.search(ln) and ln != final_line]
        error_line = next(
            (ln for ln in reversed(lines) if _ERR_HTTP_RE.search(ln) or _ERR_EXC_RE.search(ln)),
            None,
        )
        if error_line:
            signal_lines = [ln for ln in signal_lines if ln != error_line]
            signal_lines.append(f"[LỖI GIỮ LẠI]: {error_line}")
        gist_lines = signal_lines[-2:] + [final_line]
        # Keep the newest high-signal lines and the final result within the compact receipt budget.
        unique_lines = list(dict.fromkeys(gist_lines))
        cap = max(0, int(max_gist))
        separators = 3 * max(0, len(unique_lines) - 1)
        available = max(0, cap - separators)
        widths = [available // len(unique_lines)] * len(unique_lines)
        for i in range(available % len(unique_lines)):
            widths[i] += 1
        clipped = []
        for i, (line, width) in enumerate(zip(unique_lines, widths)):
            if len(line) <= width:
                clipped.append(line)
            elif i == len(unique_lines) - 1 and width > 6:
                head = (width - 3) // 2
                tail = width - 3 - head
                clipped.append(f"{line[:head]}...{line[-tail:]}")
            else:
                clipped.append(line[:width])
        gist = " | ".join(clipped)[:cap]
    elif status.startswith("ERR") and lines:
        gist = lines[-1][:max_gist]
    elif lines:
        gist = lines[0][:max_gist]
    else:
        gist = ""
    parts = [tool_name or "tool"]
    if target and target != tool_name:
        parts.append(target)
    parts.append(status)
    parts.append(f"len={len(text)}")
    head = " | ".join(parts)
    return f"[biên lai: {head}{saved}] {gist}".strip()


_READONLY_TOOLS = frozenset({"read_file", "view_image", "extract_vision", "check_jobs"})
_WRITE_TOOLS = frozenset({"write_file", "edit_file", "gui_desktop", "x11_gui", "start_job", "kill_job"})
_BASH_WRITE_RE = re.compile(
    r"(?:>>?|\b(?:rm|mv|cp|tee|mkdir|touch|chmod|chown|python3?|perl|node|pip)\b|"
    r"\bsed\s+-i\b|-X\s*(?:POST|PUT|PATCH|DELETE)\b|--data|-d\s)",
    re.IGNORECASE,
)
_BASH_READONLY_COMMANDS = frozenset({"cat", "cut", "file", "find", "grep", "head", "ls", "pdftotext", "rg", "sed", "sort", "stat", "tail", "uniq", "wc"})
_BASH_UNSAFE_READ_RE = re.compile(r"(?:`|\$\(|\b-(?:exec|delete|ok)\b|\bsort\b[^;&|]*\s-o(?:\s|$))", re.I)
# Explicit file/heading/path cues only: bare `giá`/`record(s)`/`price(s)`/`rule(s)` in generic HTML/JS/list dumps
# must NOT mark a whole tool output authoritative (was 32% of early-receipt candidates).
_AUTHORITATIVE_SOURCE_RE = re.compile(
    r"(?:/app/files/|(?<![A-Za-z])(?:polic(?:y|ies)|pricing[_\s-]*rule)(?![A-Za-z])|"
    r"ch[ií]nh\s*s[aá]ch|quy\s*(?:ch[eế]|đ[iị]nh)|đ[oơ]n\s*gi[aá]|b[aả]ng\s*gi[aá]|"
    r"th[oô]ng\s*b[aá]o\s*gi[aá]|m[aãạ]\s*l[ýy]\s*do|ngo[aạ]i\s*l[eệ])",
    re.I,
)
_HTTP_STATUS_RE = re.compile(r"(?:\bHTTP(?:/[\d.]+)?\s+|\bstatus(?:_code)?\s*[:=]\s*|\bstatus_code\s*=\s*)(2\d\d|[1-5]\d\d)\b", re.I)


def _bash_is_read_only(raw_args: str) -> bool:
    try:
        args = json.loads(raw_args) if raw_args else {}
    except (ValueError, TypeError):
        return False
    command = args.get("command") if isinstance(args, dict) else None
    if not isinstance(command, str) or not command.strip() or _BASH_WRITE_RE.search(command) or _BASH_UNSAFE_READ_RE.search(command):
        return False
    # Every command segment must be recognized; unknown shell syntax stays untouched.
    segments = re.split(r"\s*(?:&&|\|\||;|\|)\s*", command)
    for segment in segments:
        try:
            words = segment.strip().split()
        except (ValueError, TypeError):
            return False
        if not words:
            return False
        executable = words[0].rsplit("/", 1)[-1].lower()
        if executable not in _BASH_READONLY_COMMANDS:
            return False
        if executable == "pdftotext" and (len(words) < 3 or words[-1] != "-"):
            return False
    return True


def _is_authoritative_source(tname: str, raw_args: str, content: str) -> bool:
    return bool(_AUTHORITATIVE_SOURCE_RE.search(raw_args) or _AUTHORITATIVE_SOURCE_RE.search(content[:12000]))


# Error/guard markers that must never be early-compacted (any tool), even when `exit_code=0`.
_EARLY_PROTECT_RE = re.compile(
    r"(?:\[vnpt_kit WARN\]|\[PAGINATION INCOMPLETE\]|\[PARTIAL BATCH|IDEMPOTENT_SKIP|NEAR_DUPLICATE_SKIP|"
    r"read_failed|\brefused\b|\bTraceback\b|\bBLOCKER\b)",
    re.I,
)
_EARLY_EXEC_BLOCK_RE = re.compile(r"(?:\bwarn(?:ing)?\b|cảnh\s*báo|\bpinned\b|\bimmutable\b)", re.I)
_EXEC_MUTATION_RE = re.compile(
    r"(?:\b(?:post|put|patch|delete)_\w+|\b(?:post|put|patch|delete)\s*\(|\.(?:post|put|patch|delete)\b|"
    r"\b(?:apply_plan|save_plan|save_state|update_xlsx\w*|recalc_xlsx)\b|\bwrite_\w+|\bedit_\w+|\.write\w*\s*\(|"
    r"\bopen\s*\([^,()]*,\s*['\"][^'\"]*[wax+]|\bmode\s*=\s*['\"][^'\"]*[wax+]|\.(?:to_csv|to_excel|save)\s*\(|writes\.jsonl|"
    r"method\s*=\s*['\"](?:POST|PUT|PATCH|DELETE)|\b(?:urlopen|Request)\s*\([^)]*\bdata\s*=|"
    r"\bRequest\s*\(|\burlopen\s*\([^,)]+,(?!\s*(?:timeout|context|cafile|capath|cadefault)\s*=)|"
    r"\badd_data\s*\(|\bget_method\s*=|\bos\.(?:remove|unlink|rename|replace)\b|\bshutil\.)",
    re.I,
)


def _exec_code_text(raw_args: str) -> str:
    try:
        parsed = json.loads(raw_args) if raw_args else {}
    except (ValueError, TypeError):
        return raw_args or ""
    code = parsed.get("code") if isinstance(parsed, dict) else None
    return code if isinstance(code, str) else (raw_args or "")


def _exec_python_early_ok(raw_args: str, content: str) -> bool:
    """Strictly read-only, successful (`exit_code=0`), warning/error-free exec_python output."""
    m_rc = _EXIT_CODE_RE.match(content.lstrip())
    if not m_rc or m_rc.group(1) != "0":
        return False
    if _EARLY_PROTECT_RE.search(content) or _EARLY_EXEC_BLOCK_RE.search(content) or _ERR_EXIT_RE.search(content):
        return False
    if _ERR_HTTP_RE.search(content) or _ERR_EXC_RE.search(content):
        return False
    return not _EXEC_MUTATION_RE.search(_exec_code_text(raw_args))


def _format_exec_early_receipt(content: str, *, cap: int = 260) -> str:
    """<=cap chars: tool, OK, original length, `saved=` path (if any) and the last 2 non-empty output lines."""
    text = content.strip()
    saved_m = _RECEIPT_SAVED_PATH_RE.search(text)
    saved = f" | saved={saved_m.group(1)}" if saved_m else ""
    head = f"[biên lai: exec_python | OK | len={len(text)}{saved}] "
    lines = [ln.strip() for ln in text.splitlines() if ln.strip() and not ln.startswith("exit_code=")][-2:]
    room = max(0, cap - len(head) - 3 * max(0, len(lines) - 1))
    clipped: list[str] = []
    for i, ln in enumerate(lines):
        w = room // (len(lines) - i)
        ln = ln if len(ln) <= w else (ln[: max(0, w - 1)] + "…" if w > 1 else ln[:w])
        clipped.append(ln)
        room -= len(ln)
    return (head + " | ".join(clipped)).rstrip()[:cap]
_RECEIPT_HEADER_RE = re.compile(r"^\[biên lai:\s*([^\]]+)\]")
_RECEIPT_MUTATION_RE = re.compile(
    r"(?:\b(?:post|put|patch|delete)_(?:json|form)\b|\bwrite_(?:file|json|csv|xlsx)\b|"
    r"\bupdate_xlsx\w*\b|\brecalc_xlsx\b|/writes\.jsonl\b|\bHTTP\s+(?:POST|PUT|PATCH|DELETE)\b)",
    re.IGNORECASE,
)


def _index_tool_responses(messages: list[dict[str, Any]]) -> dict[str, str]:
    """Map tool_call_id -> raw tool response text."""
    lookup: dict[str, str] = {}
    for msg in messages:
        if msg.get("role") == "tool" and msg.get("tool_call_id"):
            content = msg.get("content")
            lookup[str(msg["tool_call_id"])] = content if isinstance(content, str) else ""
    return lookup


def _is_failed_tool_response(content: str) -> bool:
    """True when a paired tool response reports non-zero exit code or error."""
    text = (content or "").lstrip()
    if not text:
        return False
    m_rc = _EXIT_CODE_RE.match(text)
    if m_rc:
        return m_rc.group(1) != "0"
    if text.startswith("[biên lai:"):
        m_hdr = _RECEIPT_HEADER_RE.match(text)
        return bool(m_hdr and "| ERR" in m_hdr.group(1))
    low = text[:180].lower()
    return any(tok in low for tok in ("traceback", "syntaxerror", "lỗi ", "lỗi:", "chặn ", "error:"))


def _is_rollup_eligible_receipt(
    content: str,
    tool_name: str = "",
    raw_args: str = "",
) -> bool:
    """True only for OK, non-saved, read-only `[biên lai: ...]` receipts safe to merge."""
    if not content.startswith("[biên lai:"):
        return False
    m_hdr = _RECEIPT_HEADER_RE.match(content)
    if not m_hdr:
        return False
    hdr = m_hdr.group(1)
    if "saved=/tmp/work/" in hdr or "saved=/tmp/work/" in content:
        return False
    if "| ERR" in hdr or "| ERR" in content[:180]:
        return False
    parts = [p.strip() for p in hdr.split("|")]
    tname = (tool_name or (parts[0] if parts else "")).strip()
    if tname in _WRITE_TOOLS:
        return False
    if _RECEIPT_MUTATION_RE.search(content):
        return False
    if tname in _READONLY_TOOLS:
        return True
    if tname in ("run_bash", "run_parallel"):
        target = raw_args or (parts[1] if len(parts) > 1 else "")
        return not bool(_BASH_WRITE_RE.search(target))
    return False


def _receipt_summary_label(content: str) -> str:
    m_hdr = _RECEIPT_HEADER_RE.match(content)
    if not m_hdr:
        return "step"
    parts = [p.strip() for p in m_hdr.group(1).split("|") if p.strip()]
    keep = [p for p in parts[:3] if p != "OK" and not p.startswith("len=")]
    return ":".join(keep)[:48] if keep else "step"


def _rollup_old_receipts(
    msgs: list[dict[str, Any]],
    *,
    end_idx: int | None = None,
    immutable_indices: set[int] | None = None,
    tc_lookup: dict[str, tuple[str, str]] | None = None,
) -> int:
    """Merge consecutive OK read-only `[biên lai: ...]` messages in-place (preserving indices,
    `tool_call_id` pairing, every `saved=/tmp/work/...` path, every `ERR`, and every write receipt).
    Returns number of receipts collapsed.
    """
    limit = len(msgs) if end_idx is None else max(0, min(len(msgs), int(end_idx)))
    immutable = immutable_indices or set()
    lookup = tc_lookup if tc_lookup is not None else _index_tool_calls(msgs)
    run: list[tuple[int, str]] = []
    collapsed = 0

    def _flush() -> None:
        nonlocal collapsed
        if len(run) >= 2:
            labels = [_receipt_summary_label(c) for _, c in run]
            summary = f"[tổng hợp {len(run)} bước: {'; '.join(labels)}]"
            if len(summary) > 560:
                summary = summary[:556] + "...]"
            first_idx = run[0][0]
            msgs[first_idx]["content"] = summary
            for idx_r, _ in run[1:]:
                msgs[idx_r]["content"] = "[đã gộp]"
            collapsed += len(run) - 1
        run.clear()

    for idx in range(2, limit):
        if idx in immutable:
            _flush()
            continue
        msg = msgs[idx]
        role = msg.get("role")
        if role == "assistant":
            # Keep run open across consecutive assistant->tool receipt turns.
            continue
        if role != "tool" or not isinstance(msg.get("content"), str):
            _flush()
            continue
        content = msg["content"]
        tid = str(msg.get("tool_call_id") or "")
        tname, rargs = lookup.get(tid, ("", ""))
        if _is_rollup_eligible_receipt(content, tname, rargs):
            run.append((idx, content))
        else:
            _flush()
    _flush()
    return collapsed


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


def _is_small_ocr_read(tname: str, rargs: str, content: str, *, max_chars: int = 2000) -> bool:
    """True for compact read_file observations of `/tmp/work/ocr/*` files."""
    if tname != "read_file" or len(content) > max_chars:
        return False
    if content.startswith(("[biên lai:", "[tổng hợp ", "[đã gộp]")):
        return False
    try:
        parsed = json.loads(rargs) if rargs else {}
    except (ValueError, TypeError):
        return "/tmp/work/ocr/" in rargs
    if not isinstance(parsed, dict):
        return False
    return "/tmp/work/ocr/" in str(parsed.get("path") or "")


def _shrink_code_arg_stub(raw_args: str, cap: int = 200) -> str:
    """Collapse bulky exec_python/write_file/edit_file JSON args to a <= cap stub keeping path/save_as + truncated char count."""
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
            stub[key] = val[-48:] if len(val) > 48 else val
    code_key = ""
    code_first = ""
    code_suffix = ""
    for key in ("code", "content", "new_str", "new_text", "old_str"):
        val = parsed.get(key)
        if isinstance(val, str) and val:
            code_key = key
            code_first = next((ln.strip() for ln in val.splitlines() if ln.strip()), "")[:90]
            body_pad = "\n    pass" if (key == "code" and code_first.rstrip().endswith(":")) else ""
            code_suffix = f"{body_pad}\n# [rút gọn {len(val)} ký tự]"
            stub[key] = f"{code_first}{code_suffix}"
            break
    if not stub:
        return _shrink_tool_call_args(raw_args, cap=max(100, cap - 40))[:cap]
    out = json.dumps(stub, ensure_ascii=False)
    # Trim preview text first so the truncated char-count suffix (and basename) survive inside `cap`.
    while len(out) > cap and code_key and code_first:
        drop = max(1, len(out) - cap)
        code_first = code_first[:-drop] if drop < len(code_first) else ""
        stub[code_key] = f"{code_first}{code_suffix}" if code_first else code_suffix.lstrip()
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
        stub[k_max] = stub[k_max][drop:] if k_max in ("save_as", "path") else stub[k_max][:-drop]
        out = json.dumps(stub, ensure_ascii=False)
    return out


def _compact_recent_tool_output(content: str, *, preview_cap: int = 2600) -> str:
    """Structurally summarize an oversized recent tool output and retain its re-read hint."""
    saved_m = _SAVED_PATH_RE.search(content)
    hint_target = f"read_file('{saved_m.group(1)}')" if saved_m else "read_file/exec_python"
    err_sigs = extract_error_signatures(content, max_items=3)
    err_note = f"\n[LỖI GIỮ LẠI]: {' | '.join(err_sigs)}" if err_sigs else ""
    marker = (
        f"\n... [tool output cũ đã rút gọn, gốc {len(content)} ký tự; "
        f"cần chi tiết giữa thì gọi {hint_target}]{err_note} ...\n"
    )
    usable = max(200, preview_cap - len(marker))
    summary = summarize_structured_output(content, cap=usable, saved_path=saved_m.group(1) if saved_m else "")
    return f"{summary}{marker}"[:max(preview_cap, len(marker))]


_STRUCTURAL_DISCOVERY_RE = re.compile(
    r"<form\b|discover_write_endpoints|http_forms|pagination|total_pages|"
    r"\b(?:POST|PUT|PATCH|DELETE)\s+[^\s]+|\b(?:fields|columns|item_keys)\s*[:=]",
    re.I,
)


def _has_structural_discovery(content: str) -> bool:
    return bool(_STRUCTURAL_DISCOVERY_RE.search(content or ""))


def compact_with_budget(
    messages: list[dict[str, Any]],
    budget: ContextBudget,
    *,
    immutable_indices: set[int] | None = None,
    pinned_indices: set[int] | None = None,
    noise_indices: set[int] | None = None,
    superseded_indices: set[int] | None = None,
    keep_images: int = 1,
    protect_last_image_msgs: int = 1,
    epoch_size: int = 4,
    recent_tool_cap: int = 4800,
) -> float:
    """Compact old tool turns into typed receipts based on real token pressure.

    Freezes compaction `cutoff` to epoch boundaries (multiples of `epoch_size`) while
    `pressure < 1.12` to preserve prefix KV-cache reuse, advancing immediately on spikes.
    Returns the measured/estimated pressure ratio before compaction.
    """
    immutable = immutable_indices or set()
    pinned = pinned_indices or set()
    noise = noise_indices or set()
    superseded = superseded_indices or set()
    budget.last_rollup_count = 0
    budget.last_compacted_chars = 0
    budget.last_receipt_stats = rstats = new_receipt_stats()
    compacted_chars = 0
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
        old_c = _estimate_chars([messages[idx]])
        messages[idx]["content"] = [
            {"type": "text", "text": "[ảnh cũ đã rút gọn]"}
            if part.get("type") == "image_url"
            else part
            for part in messages[idx]["content"]
        ]
        compacted_chars += max(0, old_c - _estimate_chars([messages[idx]]))

    tc_lookup = _index_tool_calls(messages)
    resp_lookup = _index_tool_responses(messages)
    asst_turns = [
        i for i in range(len(messages))
        if messages[i].get("role") == "assistant" and messages[i].get("tool_calls")
    ]
    prev_asst_idx = asst_turns[-2] if len(asst_turns) >= 2 else -1
    protected_recent_indices: set[int] = set()
    for start in asst_turns[-4:]:
        protected_recent_indices.add(start)
        j = start + 1
        while j < len(messages) and messages[j].get("role") == "tool":
            protected_recent_indices.add(j)
            j += 1

    protected_ids = {
        str(tc.get("id") or "")
        for turn_idx in asst_turns[-2:]
        for tc in (messages[turn_idx].get("tool_calls") or [])
        if tc.get("id")
    }
    protected_indices = set(asst_turns[-2:])
    protected_indices.update(
        idx for idx, msg in enumerate(messages)
        if msg.get("role") == "tool" and str(msg.get("tool_call_id") or "") in protected_ids
    )
    # Protect the newest compact `/tmp/work/ocr/*` read_file outputs (<=2,000c each, <=6,000c total)
    # from both early receipt eviction and pressure compaction so small OCR reads don't loop.
    protected_ocr_indices: set[int] = set()
    _ocr_budget_used = 0
    for idx in range(len(messages) - 1, 1, -1):
        if idx in immutable or idx in pinned or idx in noise:
            continue
        msg = messages[idx]
        if msg.get("role") != "tool" or not isinstance(msg.get("content"), str):
            continue
        content = msg["content"]
        tid = str(msg.get("tool_call_id") or "")
        tname, rargs = tc_lookup.get(tid, ("", ""))
        if _is_small_ocr_read(tname, rargs, content, max_chars=2000):
            if _ocr_budget_used + len(content) <= 6000:
                protected_ocr_indices.add(idx)
                _ocr_budget_used += len(content)

    for idx, msg in enumerate(messages):
        if msg.get("role") != "tool" or idx in pinned or idx in immutable:
            continue
        if idx in protected_recent_indices and idx not in superseded and idx not in noise:
            _bump(rstats, "candidates", "skip_newest")
            continue
        if idx in protected_ocr_indices:
            _bump(rstats, "candidates", "skip_ocr")
            continue
        content = msg.get("content")
        if not isinstance(content, str):
            continue
        if len(content) <= 1200:
            _bump(rstats, "candidates", "skip_short")
            continue
        tid = str(msg.get("tool_call_id") or "")
        tname, rargs = tc_lookup.get(tid, ("", ""))
        if tid in protected_ids:
            _bump(rstats, "candidates", "skip_newest")
            continue
        if tname not in ("read_file", "run_bash", "http_get", "exec_python"):
            _bump(rstats, "candidates", "skip_tool")
            continue
        if _is_failed_tool_response(content) or _EARLY_PROTECT_RE.search(content):
            _bump(rstats, "candidates", "skip_failed")
            continue
        if _is_authoritative_source(tname, rargs, content):
            _bump(rstats, "candidates", "skip_authoritative")
            continue
        if tname == "run_bash":
            if not _bash_is_read_only(rargs):
                _bump(rstats, "candidates", "skip_tool")
                continue
            if not _EXIT_CODE_RE.match(content.lstrip()) or _EXIT_CODE_RE.match(content.lstrip()).group(1) != "0":
                _bump(rstats, "candidates", "skip_failed")
                continue
        elif tname == "http_get":
            status_m = _HTTP_STATUS_RE.search(content[:1000])
            if not status_m or not 200 <= int(status_m.group(1)) < 300:
                _bump(rstats, "candidates", "skip_failed")
                continue
        elif tname == "exec_python":
            if not _exec_python_early_ok(rargs, content):
                _bump(rstats, "candidates", "skip_failed" if _is_failed_tool_response(content) else "skip_tool")
                continue
        elif content.lstrip().startswith(("Lỗi ", "Lỗi:", "Không thể đọc", "Không đọc được")):
            _bump(rstats, "candidates", "skip_failed")
            continue
        new_content = _format_exec_early_receipt(content) if tname == "exec_python" else format_typed_receipt(tname, rargs, content)
        _bump(rstats, "candidates")
        if len(new_content) < len(content):
            msg["content"] = new_content
            compacted_chars += len(content) - len(new_content)
            _bump(rstats, "emitted")

    # Unconditionally shrink bulky (>1,200c) code/file args to <=200c stubs even below pressure 0.78:
    #   - >=2 turns old: always shrink (unless immutable)
    #   - 1 turn old (prev_asst_idx): shrink if succeeded (non-empty, not failed); keep failed script readable.
    #   - latest turn (asst_turns[-1]): always keep readable.
    for idx in asst_turns[:-1]:
        if idx in immutable:
            continue
        is_prev_turn = idx == prev_asst_idx
        for tc in messages[idx].get("tool_calls") or []:
            fn = tc.get("function")
            if not isinstance(fn, dict) or not isinstance(fn.get("arguments"), str):
                continue
            if fn.get("name") in ("exec_python", "write_file", "edit_file") and len(fn["arguments"]) > 1200:
                if is_prev_turn:
                    resp_txt = resp_lookup.get(str(tc.get("id") or ""), "")
                    if not resp_txt or _is_failed_tool_response(resp_txt):
                        if len(fn["arguments"]) <= 4000:
                            continue
                        old_arg = fn["arguments"]
                        new_arg = _shrink_code_arg_stub(old_arg, cap=800)
                        if len(new_arg) < len(old_arg):
                            fn["arguments"] = new_arg
                            compacted_chars += len(old_arg) - len(new_arg)
                        continue
                old_arg = fn["arguments"]
                new_arg = _shrink_code_arg_stub(old_arg, cap=200)
                if len(new_arg) < len(old_arg):
                    fn["arguments"] = new_arg
                    compacted_chars += len(old_arg) - len(new_arg)

    if pressure < 0.88 and len(messages) <= 44:
        if pressure >= 0.84:
            before_chars = _estimate_chars(messages)
            budget.last_rollup_count = _rollup_old_receipts(
                messages, end_idx=max(2, len(messages) - 4), immutable_indices=immutable, tc_lookup=tc_lookup
            )
            if budget.last_rollup_count > 0:
                compacted_chars += max(0, before_chars - _estimate_chars(messages))
        budget.last_compacted_chars = compacted_chars
        return pressure

    aggressive = pressure >= 1.25
    keep_recent = 6 if aggressive else 10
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
    arg_cap = 160 if aggressive else (220 if pressure >= 1.15 else 360)
    old_asst_cap = 160 if pressure >= 1.15 else 280
    eff_recent_tool_cap = min(recent_tool_cap, 3200 if pressure >= 1.45 else 4800)
    eff_recent_preview_cap = min(2600, max(900, eff_recent_tool_cap - 300))

    # Shrink bulky code/file payloads and oversized non-final tool outputs inside `keep_recent`
    # while keeping the latest turn and the immediately preceding failed script readable.
    recent_end = max(cutoff, _latest_turn_start(messages))
    for idx in range(cutoff, recent_end):
        if idx in immutable:
            continue
        msg = messages[idx]
        role = msg.get("role")
        if role == "assistant":
            is_prev_turn = idx == prev_asst_idx
            for tc in msg.get("tool_calls") or []:
                fn = tc.get("function")
                if not isinstance(fn, dict) or not isinstance(fn.get("arguments"), str):
                    continue
                if fn.get("name") in ("exec_python", "write_file", "edit_file") and len(fn["arguments"]) > 600:
                    if is_prev_turn:
                        resp_txt = resp_lookup.get(str(tc.get("id") or ""), "")
                        if _is_failed_tool_response(resp_txt):
                            if len(fn["arguments"]) <= 4000:
                                continue
                            old_arg = fn["arguments"]
                            new_arg = _shrink_code_arg_stub(old_arg, cap=800)
                            if len(new_arg) < len(old_arg):
                                fn["arguments"] = new_arg
                                compacted_chars += len(old_arg) - len(new_arg)
                            continue
                    old_arg = fn["arguments"]
                    new_arg = _shrink_code_arg_stub(old_arg, cap=200)
                    if len(new_arg) < len(old_arg):
                        fn["arguments"] = new_arg
                        compacted_chars += len(old_arg) - len(new_arg)
        elif role == "tool" and isinstance(msg.get("content"), str):
            content = msg["content"]
            if idx not in immutable and idx not in pinned and (idx in superseded or idx in noise) and not content.startswith(_RECEIPT_PREFIXES):
                tid = str(msg.get("tool_call_id") or "")
                tname, rargs = tc_lookup.get(tid, ("", ""))
                receipt_cap = 380 if _has_structural_discovery(content) else 260
                msg["content"] = format_typed_receipt(tname, rargs, content, max_gist=receipt_cap)
                compacted_chars += max(0, len(content) - len(msg["content"]))
            elif idx not in immutable and idx not in pinned and len(content) > eff_recent_tool_cap and "[tool output cũ đã rút gọn" not in content:
                new_content = _compact_recent_tool_output(content, preview_cap=eff_recent_preview_cap)
                compacted_chars += max(0, len(content) - len(new_content))
                msg["content"] = new_content

    for idx in range(2, cutoff):
        if idx in immutable or (idx in protected_recent_indices and idx not in superseded and idx not in noise):
            continue
        msg = messages[idx]
        role = msg.get("role")
        if role == "assistant":
            for tc in msg.get("tool_calls") or []:
                fn = tc.get("function")
                if isinstance(fn, dict) and isinstance(fn.get("arguments"), str):
                    old_arg = fn["arguments"]
                    if fn.get("name") == "pin_fact":
                        new_arg = '{"fact": "(đã ghim)"}'
                    elif fn.get("name") in ("exec_python", "write_file", "edit_file") and len(old_arg) > 600:
                        new_arg = _shrink_code_arg_stub(old_arg, cap=200)
                    else:
                        new_arg = _shrink_tool_call_args(old_arg, cap=arg_cap)
                    if new_arg != old_arg:
                        compacted_chars += max(0, len(old_arg) - len(new_arg))
                        fn["arguments"] = new_arg
            content = msg.get("content")
            if isinstance(content, str) and len(content) > old_asst_cap:
                new_content = _head_tail(content, old_asst_cap, head_ratio=0.45)
                compacted_chars += max(0, len(content) - len(new_content))
                msg["content"] = new_content
        elif role == "tool" and isinstance(msg.get("content"), str):
            content = msg["content"]
            tid = str(msg.get("tool_call_id") or "")
            tname, rargs = tc_lookup.get(tid, ("", ""))
            if idx not in pinned and (idx in superseded or idx in noise):
                if not content.startswith(_RECEIPT_PREFIXES):
                    receipt_cap = 380 if _has_structural_discovery(content) else 260
                    msg["content"] = format_typed_receipt(tname, rargs, content, max_gist=receipt_cap)
                    compacted_chars += max(0, len(content) - len(msg["content"]))
                    _bump(rstats, "candidates", "emitted")
                continue
            if _is_authoritative_source(tname, rargs, content):
                if idx not in pinned and not content.startswith(_RECEIPT_PREFIXES):
                    _bump(rstats, "candidates", "skip_authoritative")
                continue
            if idx in pinned:
                cap = 1400 if aggressive else 2400
                if len(content) > cap:
                    new_content = _compact_tool_output(content, cap, "pinned")
                    compacted_chars += max(0, len(content) - len(new_content))
                    msg["content"] = new_content
                continue
            # Normal and noise old tool outputs collapse to clean typed receipts.
            if content.startswith(_RECEIPT_PREFIXES):
                continue
            if idx in protected_ocr_indices:
                _bump(rstats, "candidates", "skip_ocr")
                continue
            if len(content) > 320:
                new_content = format_typed_receipt(tname, rargs, content, max_gist=380 if _has_structural_discovery(content) else 260)
                compacted_chars += max(0, len(content) - len(new_content))
                msg["content"] = new_content
                _bump(rstats, "candidates", "emitted")
            else:
                _bump(rstats, "candidates", "skip_short")
    if pressure >= 0.75:
        before_chars = _estimate_chars(messages)
        budget.last_rollup_count = _rollup_old_receipts(
            messages, end_idx=cutoff, immutable_indices=immutable, tc_lookup=tc_lookup
        )
        if budget.last_rollup_count > 0:
            compacted_chars += max(0, before_chars - _estimate_chars(messages))
    budget.last_compacted_chars = compacted_chars
    return pressure
