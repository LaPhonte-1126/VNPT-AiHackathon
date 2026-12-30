"""Runtime hygiene guards: failure fingerprinting, token guard, and Vietnamese NFC label guard."""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import posixpath
import re
import unicodedata
from typing import Any


# ---------------------------------------------------------------------------
# 1. Canonical failure fingerprinting & 3-attempt fix-loop circuit breaker
# ---------------------------------------------------------------------------

_HTTP_5XX_RE = re.compile(
    r"\b(?:HTTP[/\s]\d(?:\.\d)?\s*|status[_ ]?code[\"']?\s*[:=]\s*|error\s+)5\d\d\b"
    r"|\b50[0-4]\s+(?:internal server|bad gateway|service unavailable|gateway timeout)",
    re.IGNORECASE,
)
_HTTP_4XX_RE = re.compile(
    r"\b(?:HTTP[/\s]\d(?:\.\d)?\s*|status[_ ]?code[\"']?\s*[:=]\s*|error\s+)4\d\d\b"
    r"|\b40[01345]\s+(?:bad request|unauthorized|forbidden|not found|method not allowed)"
    r"|\b429\s+too many requests",
    re.IGNORECASE,
)
_TIMEOUT_RE = re.compile(
    r"\b(?:timed?\s*out|timeouterror|deadline exceeded|read timeout|connect timeout)\b",
    re.IGNORECASE,
)
_IMPORT_ERR_RE = re.compile(r"\b(?:ModuleNotFoundError|ImportError)\b")
_SYNTAX_ERR_RE = re.compile(r"\b(?:SyntaxError|IndentationError|TabError)\b")
_FILE_NOT_FOUND_RE = re.compile(r"\b(?:FileNotFoundError|No such file or directory)\b", re.IGNORECASE)
_PERM_ERR_RE = re.compile(r"\b(?:PermissionError|Permission denied|EACCES)\b", re.IGNORECASE)
_JSON_ERR_RE = re.compile(r"\b(?:JSONDecodeError|Expecting value|Invalid JSON|json\.decoder)\b", re.IGNORECASE)
_KEY_ATTR_ERR_RE = re.compile(r"\b(?:KeyError|AttributeError)\b")
_VALUE_TYPE_ERR_RE = re.compile(r"\b(?:ValueError|TypeError|ZeroDivisionError|IndexError)\b")
_ASSERT_ERR_RE = re.compile(r"\bAssertionError\b")
_GUI_NO_DIFF_RE = re.compile(r"(?:KHÔNG đổi|LẶP\s+S\d+|diff\s*=\s*0(?:\.0+)?%|no visual change|stuck=[2-9])", re.IGNORECASE)
_SOFT_ERR_RE = re.compile(r'("error"\s*:|"errors"\s*:|\btraceback\b|\blỗi\b|\bfailed\b|\bexception\b)', re.IGNORECASE)
_EXC_LINE_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.]*(?:Error|Exception|Exit|Interrupt)\s*:")
_EXIT_CODE_RE = re.compile(r"\bexit_code\s*=\s*-?\d+\b", re.IGNORECASE)

_ISO_TS_RE = re.compile(r"\b\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:[.,]\d+)?(?:Z|[+-]\d{2}:?\d{2})?\b")
_EPOCH_TS_RE = re.compile(r"\b\d{10,13}\b")
_UUID_RE = re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.IGNORECASE)
_HEX_ADDR_RE = re.compile(r"\b0x[0-9a-fA-F]+\b")
_PID_RE = re.compile(r"\bpid\s*[:= ]\s*\d+\b", re.IGNORECASE)
_PORT_RE = re.compile(r"(?<=:)\d{4,5}\b|\bport\s*[:= ]\s*\d{2,5}\b", re.IGNORECASE)
_LINE_NO_RE = re.compile(r"\bline\s+\d+\b", re.IGNORECASE)
_TMP_SOLVE_RE = re.compile(r"/tmp/solve_[^\s:'\",)]+\.py")
_TMP_CMD_RE = re.compile(r"/tmp/work/outputs/cmd_\d+\.txt")
_WS_RE = re.compile(r"\s+")


def _classify_failure(output_text: str, exit_code: int | None) -> str:
    txt = output_text or ""
    if _TIMEOUT_RE.search(txt):
        return "timeout"
    if _HTTP_5XX_RE.search(txt):
        return "http_5xx"
    if _HTTP_4XX_RE.search(txt):
        return "http_4xx"
    if _IMPORT_ERR_RE.search(txt):
        return "import_error"
    if _SYNTAX_ERR_RE.search(txt):
        return "syntax_error"
    if _FILE_NOT_FOUND_RE.search(txt):
        return "file_not_found"
    if _PERM_ERR_RE.search(txt):
        return "permission_error"
    if _JSON_ERR_RE.search(txt):
        return "json_error"
    if _KEY_ATTR_ERR_RE.search(txt):
        return "key_attr_error"
    if _VALUE_TYPE_ERR_RE.search(txt):
        return "value_type_error"
    if _ASSERT_ERR_RE.search(txt):
        return "assertion_error"
    if _GUI_NO_DIFF_RE.search(txt):
        return "gui_no_diff"
    if exit_code is not None and exit_code != 0:
        return "nonzero_exit"
    if _SOFT_ERR_RE.search(txt):
        return "soft_error"
    return "unknown_error"


def _scrub_volatile(text: str) -> str:
    s = _ISO_TS_RE.sub("<TS>", text)
    s = _UUID_RE.sub("<UUID>", s)
    s = _HEX_ADDR_RE.sub("<ADDR>", s)
    s = _PID_RE.sub("pid=<PID>", s)
    s = _PORT_RE.sub("<PORT>", s)
    s = _LINE_NO_RE.sub("line <N>", s)
    s = _TMP_SOLVE_RE.sub("/tmp/solve_<N>.py", s)
    s = _TMP_CMD_RE.sub("/tmp/work/outputs/cmd_<N>.txt", s)
    s = _EPOCH_TS_RE.sub("<EPOCH>", s)
    s = _WS_RE.sub(" ", s).strip()
    return s[:220]


def _extract_stable_excerpt(output_text: str) -> str:
    lines = [ln.strip() for ln in (output_text or "").replace("\r\n", "\n").splitlines() if ln.strip()]
    if not lines:
        return ""
    for ln in reversed(lines):
        if _EXC_LINE_RE.match(ln):
            return _scrub_volatile(ln)
    for ln in lines:
        if _HTTP_5XX_RE.search(ln) or _HTTP_4XX_RE.search(ln) or '"error"' in ln.lower() or '"errors"' in ln.lower():
            return _scrub_volatile(ln)
    for ln in lines:
        if (
            _TIMEOUT_RE.search(ln)
            or _FILE_NOT_FOUND_RE.search(ln)
            or _PERM_ERR_RE.search(ln)
            or _GUI_NO_DIFF_RE.search(ln)
            or _SOFT_ERR_RE.search(ln)
        ):
            return _scrub_volatile(ln)
    for ln in lines:
        if not _EXIT_CODE_RE.fullmatch(ln):
            return _scrub_volatile(ln)
    return _scrub_volatile(lines[0])


@dataclass(frozen=True)
class FailureFingerprint:
    digest: str
    failure_class: str
    stable_excerpt: str
    exit_code: int | None
    tool_name: str
    target: str


@dataclass(frozen=True)
class ShiftCauseSignal:
    level: int
    attempts: int
    fingerprint: FailureFingerprint
    directive: str


def canonical_failure_fingerprint(
    tool_name: str,
    output_text: str,
    *,
    target: str = "",
    exit_code: int | None = None,
    real_path_state: str = "",
) -> FailureFingerprint:
    """Build a deterministic canonical fingerprint without hashing patch/code text."""
    tool = (tool_name or "").strip()
    norm_target = (target or "").strip()
    failure_class = _classify_failure(output_text, exit_code)
    stable_excerpt = _extract_stable_excerpt(output_text)
    payload = {
        "v": 1,
        "tool": tool,
        "failure_class": failure_class,
        "exit_code": exit_code,
        "stable_excerpt": stable_excerpt,
        "real_path_state": (real_path_state or "").strip(),
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    digest = hashlib.sha256(encoded).hexdigest()[:12]
    return FailureFingerprint(
        digest=digest,
        failure_class=failure_class,
        stable_excerpt=stable_excerpt,
        exit_code=exit_code,
        tool_name=tool,
        target=norm_target,
    )


def _format_shift_cause_directive(level: int, attempts: int, fp: FailureFingerprint) -> str:
    excerpt = fp.stable_excerpt or "(không có trích đoạn lỗi rõ)"
    if level >= 3:
        return (
            f"[SHIFT_CAUSE L3 | {fp.failure_class} | lần {attempts}/3 | fp={fp.digest}] "
            f"Trích đoạn: `{excerpt}`.\n"
            "ĐÃ HẾT NGÂN SÁCH 3 LẦN SỬA CÙNG HƯỚNG. Dừng vá cùng cơ chế cũ; trước khi sửa tiếp, "
            "hãy chạy bước kiểm chứng độc lập trên ranh giới chưa quan sát tiếp theo "
            "(input thực tế / schema / config / hợp đồng API / tiến trình / persistence read-back)."
        )
    return (
        f"[SHIFT_CAUSE L2 | {fp.failure_class} | lần {attempts} | fp={fp.digest}] "
        f"Trích đoạn: `{excerpt}`.\n"
        "Lỗi chuẩn hóa đã lặp lại lần thứ 2. Không lặp lại bản vá tương tự; "
        "hãy kiểm tra nguyên nhân gốc ở ranh giới input/schema/config/API/process/persistence trước khi sửa tiếp."
    )


class FixLoopTracker:
    """Tracks repeated canonical failures within one progress epoch."""

    def __init__(self) -> None:
        self.fp_counts: dict[str, int] = {}
        self.target_counts: dict[tuple[str, str], int] = {}

    def reset_epoch(self) -> None:
        """Clear attempt counters after verified forward progress."""
        self.fp_counts.clear()
        self.target_counts.clear()

    def record_failure(
        self,
        tool_name: str,
        output_text: str,
        *,
        target: str = "",
        exit_code: int | None = None,
        real_path_state: str = "",
        is_read_only: bool = False,
    ) -> ShiftCauseSignal | None:
        """Record a failure and emit a level 2/3 SHIFT_CAUSE signal when looping."""
        if is_read_only:
            return None

        fp = canonical_failure_fingerprint(
            tool_name,
            output_text,
            target=target,
            exit_code=exit_code,
            real_path_state=real_path_state,
        )
        fp_n = self.fp_counts.get(fp.digest, 0) + 1
        self.fp_counts[fp.digest] = fp_n

        tgt_n = 0
        if fp.target:
            tkey = (fp.tool_name, fp.target)
            tgt_n = self.target_counts.get(tkey, 0) + 1
            self.target_counts[tkey] = tgt_n

        if fp_n >= 3 or tgt_n >= 3:
            attempts = max(fp_n, tgt_n)
            return ShiftCauseSignal(
                level=3,
                attempts=attempts,
                fingerprint=fp,
                directive=_format_shift_cause_directive(3, attempts, fp),
            )
        if fp_n == 2:
            return ShiftCauseSignal(
                level=2,
                attempts=2,
                fingerprint=fp,
                directive=_format_shift_cause_directive(2, 2, fp),
            )
        return None


# ---------------------------------------------------------------------------
# 2. Edit-aware duplicate-read guard, context-pressure notices & cache metrics
# ---------------------------------------------------------------------------

def _safe_nonneg_int(value: Any) -> int:
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0


def extract_cached_tokens(usage: Any) -> int:
    """Safely extract prompt cached token count from OpenAI-style usage objects or dicts."""
    if usage is None:
        return 0
    details = usage.get("prompt_tokens_details") if isinstance(usage, dict) else getattr(usage, "prompt_tokens_details", None)
    if details is not None:
        nested = details.get("cached_tokens") if isinstance(details, dict) else getattr(details, "cached_tokens", None)
        if nested is not None:
            return _safe_nonneg_int(nested)
    direct = usage.get("cached_tokens") if isinstance(usage, dict) else getattr(usage, "cached_tokens", None)
    return _safe_nonneg_int(direct)


@dataclass
class _ReadEntry:
    count: int = 0
    epoch_reads: int = 0
    unedited_reads: int = 0
    total_bytes: int = 0
    epoch_bytes: int = 0
    warned: bool = False


def _norm_path(path: str) -> str:
    raw = (path or "").strip()
    if not raw:
        return ""
    return posixpath.normpath(raw.replace("\\", "/"))


class TokenGuard:
    """Per-task token hygiene guard tracking duplicate reads, prompt pressure, and cache hits."""

    def __init__(
        self,
        *,
        dup_unedited_threshold: int = 3,
        dup_total_threshold: int = 4,
        dup_min_bytes: int = 12_000,
        ctx_thresholds: tuple[int, ...] = (24_000, 40_000, 52_000),
        reset_below_tokens: int = 16_000,
    ) -> None:
        self._dup_unedited_threshold = max(1, int(dup_unedited_threshold))
        self._dup_total_threshold = max(1, int(dup_total_threshold))
        self._dup_min_bytes = max(0, int(dup_min_bytes))
        self._ctx_thresholds = tuple(sorted(max(1, int(t)) for t in ctx_thresholds))
        self._reset_below_tokens = max(0, int(reset_below_tokens))

        self._reads: dict[str, _ReadEntry] = {}
        self._fired_ctx: set[int] = set()
        self.last_prompt_tokens: int = 0
        self.total_prompt_tokens: int = 0
        self.total_cached_tokens: int = 0
        self.cache_hits: int = 0
        self.cache_misses: int = 0
        self.dup_read_warnings: int = 0
        self.model_switches: int = 0
        self._last_model: str = ""

    def record_read(self, path: str, byte_len: int, *, targeted: bool = False) -> str | None:
        """Record a file read; emit a one-shot warning per unedited duplicate-read cycle."""
        key = _norm_path(path)
        if not key:
            return None
        entry = self._reads.get(key)
        if entry is None:
            entry = _ReadEntry()
            self._reads[key] = entry
        b = max(0, int(byte_len))
        entry.count += 1
        entry.epoch_reads += 1
        entry.total_bytes += b
        entry.epoch_bytes += b
        if not targeted:
            entry.unedited_reads += 1

        if (
            not entry.warned
            and entry.epoch_bytes >= self._dup_min_bytes
            and (
                entry.unedited_reads >= self._dup_unedited_threshold
                or entry.epoch_reads >= self._dup_total_threshold
            )
        ):
            entry.warned = True
            self.dup_read_warnings += 1
            return (
                f"[Token Guard] Tệp `{key}` đã bị đọc {entry.count} lần "
                f"({entry.unedited_reads} lần chưa sửa, ~{entry.epoch_bytes:,} byte). "
                "Dùng `read_file(..., outline=True)` / `start_line`/`end_line` hoặc `exec_python` với "
                "`vnpt_kit` (`quick_outline`/`read_slices`/`batch_search`) thay vì đọc lại toàn bộ tệp."
            )
        return None

    def record_edit(self, path: str) -> None:
        """Reset unedited-read counters for a file after it is modified."""
        key = _norm_path(path)
        if not key:
            return
        entry = self._reads.get(key)
        if entry is not None:
            entry.epoch_reads = 0
            entry.unedited_reads = 0
            entry.epoch_bytes = 0
            entry.warned = False

    def record_prompt_usage(
        self,
        prompt_tokens: int,
        *,
        cached_tokens: int = 0,
        model: str = "",
    ) -> str | None:
        """Track prompt/cache telemetry and emit one-shot context-pressure notices."""
        pt = max(0, int(prompt_tokens))
        ct = max(0, min(pt, int(cached_tokens))) if pt > 0 else max(0, int(cached_tokens))

        clean_model = (model or "").strip()
        if clean_model:
            if self._last_model and clean_model != self._last_model:
                self.model_switches += 1
            self._last_model = clean_model

        if pt <= 0:
            self.total_cached_tokens += ct
            return None

        self.last_prompt_tokens = pt
        self.total_prompt_tokens += pt
        self.total_cached_tokens += ct
        if ct > 0:
            self.cache_hits += 1
        else:
            self.cache_misses += 1

        if pt < self._reset_below_tokens:
            self._fired_ctx.clear()
            return None

        crossed = [t for t in self._ctx_thresholds if pt >= t and t not in self._fired_ctx]
        if not crossed:
            return None
        highest = max(crossed)
        self._fired_ctx.update(crossed)
        idx = self._ctx_thresholds.index(highest)
        if idx >= len(self._ctx_thresholds) - 1:
            level = "NGHIÊM TRỌNG"
            advice = "Ưu tiên ghim `plan`/`policy`, tránh đọc nguyên tệp, chuẩn bị nén/chốt sớm."
        elif idx >= 1:
            level = "CAO"
            advice = "Chỉ đọc theo `outline`/`read_slices`, gom xử lý trong `exec_python`."
        else:
            level = "CẢNH BÁO"
            advice = "Giảm output thừa, tra cứu chọn lọc thay vì in toàn văn."
        return f"[Token Guard] Áp lực ngữ cảnh {level} (~{pt:,} token prompt >= {highest:,}). {advice}"

    def telemetry(self) -> dict[str, Any]:
        """Return compact telemetry summary for logs and task summaries."""
        hit_rate = (
            round(self.total_cached_tokens / self.total_prompt_tokens, 4)
            if self.total_prompt_tokens > 0
            else 0.0
        )
        return {
            "last_prompt_tokens": self.last_prompt_tokens,
            "cached_tokens_total": self.total_cached_tokens,
            "cache_hit_rate": hit_rate,
            "cache_hits": self.cache_hits,
            "cache_misses": self.cache_misses,
            "dup_read_warnings": self.dup_read_warnings,
            "model_switches": self.model_switches,
        }


# ---------------------------------------------------------------------------
# 3. Pre-execution Vietnamese UTF-8 NFC diacritic label guard
# ---------------------------------------------------------------------------

_BACKTICK_SPAN_RE = re.compile(r"`([^`\n]{4,160})`")
_VN_LABEL_WRITE_HINT_RE = re.compile(
    r"(?:post_form|post_json|put_json|patch_json|post_many|\.(?:post|put|patch)\s*\(|"
    r"\bcurl\b|/app/output/|write_text|write_json|json\.dump)",
    re.IGNORECASE,
)


def _strip_vn_accents_guard(text: str) -> str:
    """Strip Vietnamese diacritics to plain ASCII letters for mismatch detection."""
    s = unicodedata.normalize("NFKD", str(text or ""))
    s = "".join(ch for ch in s if not unicodedata.combining(ch))
    return s.replace("đ", "d").replace("Đ", "D")


def extract_required_vn_labels(instruction: str) -> list[str]:
    """Extract distinct Vietnamese diacritic `Label:` prefixes specified in backticks in `instruction`."""
    found: list[str] = []
    seen: set[str] = set()
    for m in _BACKTICK_SPAN_RE.finditer(instruction or ""):
        span = unicodedata.normalize("NFC", m.group(1)).strip()
        if ":" not in span:
            continue
        prefix = span.split(":", 1)[0].strip()
        if not (6 <= len(prefix) <= 60):
            continue
        if "/" in prefix or "\\" in prefix or "://" in prefix:
            continue
        words = prefix.split()
        if len(words) < 2:
            continue
        if _strip_vn_accents_guard(prefix).lower() == prefix.lower():
            continue
        label = " ".join(words) + ":"
        key = label.lower()
        if key not in seen:
            seen.add(key)
            found.append(label)
    return found


def check_vn_label_diacritic_guard(
    text: str,
    required_labels: list[str],
    *,
    check_write_intent: bool = True,
) -> str | None:
    """Block a write/mutation command if it uses an ASCII-stripped form of a required Vietnamese label."""
    if not required_labels or not text:
        return None
    if check_write_intent and not _VN_LABEL_WRITE_HINT_RE.search(text):
        return None
    norm = re.sub(r"\s+", " ", unicodedata.normalize("NFC", text)).lower()
    for label in required_labels:
        exact_low = re.sub(r"\s+", " ", unicodedata.normalize("NFC", label)).lower()
        ascii_low = re.sub(r"\s+", " ", _strip_vn_accents_guard(label)).lower()
        if not ascii_low or ascii_low == exact_low:
            continue
        if ascii_low in norm and exact_low not in norm:
            return (
                f"CHẶN TRƯỚC KHI CHẠY (MẤT DẤU TIẾNG VIỆT): Đề bài yêu cầu đúng nhãn có dấu `{label}` "
                f"nhưng mã lệnh/nội dung đang viết dạng không dấu `{ascii_low}`. "
                "Lệnh CHƯA được thực thi (không có tác động phụ); hãy sửa sang đúng tiếng Việt có dấu UTF-8 NFC rồi chạy lại."
            )
    return None
