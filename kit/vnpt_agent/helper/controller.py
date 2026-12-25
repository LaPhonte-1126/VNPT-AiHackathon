"""Closed-loop controller primitives: latency-driven deadline, progress tracking, OCR/model cascade.

Replaces fixed magic-number thresholds (`0.82 * 540`, `2 solo clicks`, blind `GUI_PREFER_PRO`,
blind `high_precision=True` OCR) with feedback driven by real runtime observations.
"""
from __future__ import annotations

import re
from typing import Any

from .config import TASK_SOFT_BUDGET_SEC

_BROKEN_TABLE_MIN_ROWS = 3
_OCR_UNCERTAIN_RE = re.compile(r"\[mờ\]|\[không đọc rõ\]|không thể đọc|không rõ chữ", re.IGNORECASE)
_EXEC_HEADER_META_RE = re.compile(r"^(exit_code=-?\d+)\s*\([^)]*\)\s*$", re.MULTILINE)
_VOLATILE_META_RE = re.compile(
    r"\b(?:elapsed|duration|pid|timestamp|script)\s*=\s*[^\s,;)]+",
    re.IGNORECASE,
)


def normalize_exec_obs_for_hash(text: str) -> str:
    """Strip volatile execution header/metadata (script name, byte count, timings) before hashing.

    Prevents comment-only script edits from dodging ProgressTracker cycle detection.
    """
    raw = (text or "").replace("\r\n", "\n").strip()
    if not raw:
        return ""
    raw = _EXEC_HEADER_META_RE.sub(r"\1", raw)
    lines: list[str] = []
    for ln in raw.splitlines():
        cleaned = _VOLATILE_META_RE.sub("", ln).strip()
        if cleaned:
            lines.append(re.sub(r"[ \t]+", " ", cleaned))
    return "\n".join(lines)


class StepLatencyTracker:
    """EWMA + recent-window tracker for real LLM+tool turn latency inside one task."""

    def __init__(self, *, default_sec: float = 9.0, alpha: float = 0.35, max_samples: int = 16) -> None:
        self._default = float(default_sec)
        self._alpha = float(alpha)
        self._max_samples = max_samples
        self._ewma: float | None = None
        self._samples: list[float] = []
        self._model_samples: dict[str, list[float]] = {}
        self._model_timeouts: dict[str, int] = {}

    def record_model(self, model_name: str, duration_sec: float, *, timed_out: bool = False) -> None:
        key = "pro" if "pro" in (model_name or "").lower() else "swift"
        val = max(0.5, min(90.0, float(duration_sec)))
        buf = self._model_samples.setdefault(key, [])
        buf.append(val)
        if len(buf) > self._max_samples:
            del buf[: len(buf) - self._max_samples]
        if timed_out:
            self._model_timeouts[key] = min(3, self._model_timeouts.get(key, 0) + 1)
        elif self._model_timeouts.get(key, 0) > 0:
            self._model_timeouts[key] -= 1

    def llm_cap_for(self, model_name: str, elapsed: float, soft_budget: float = TASK_SOFT_BUDGET_SEC) -> float:
        """Dynamic per-call timeout derived from measured per-model latency and recent timeouts."""
        key = "pro" if "pro" in (model_name or "").lower() else "swift"
        buf = self._model_samples.get(key) or []
        base = 45.0 if key == "pro" else 35.0
        if len(buf) >= 2:
            ordered = sorted(buf)
            p75 = ordered[min(len(ordered) - 1, int(0.75 * (len(ordered) - 1)))]
            est = max(12.0, min(75.0, max(base, 2.8 * p75)))
        else:
            est = base
        to_n = self._model_timeouts.get(key, 0)
        if to_n > 0:
            est = min(75.0, est + 10.0 * min(2, to_n))
        rem_safe = max(12.0, (soft_budget - 10.0) - elapsed)
        return round(min(est, rem_safe), 1)

    def record(self, duration_sec: float) -> None:
        val = max(0.5, min(60.0, float(duration_sec)))
        self._samples.append(val)
        if len(self._samples) > self._max_samples:
            del self._samples[: len(self._samples) - self._max_samples]
        if self._ewma is None:
            self._ewma = val
        else:
            self._ewma = self._alpha * val + (1.0 - self._alpha) * self._ewma

    @property
    def sample_count(self) -> int:
        return len(self._samples)

    def estimate_sec(self) -> float:
        """Conservative latency estimate blending recent median and EWMA, clamped to [2, 45]s."""
        if not self._samples:
            return self._default
        ordered = sorted(self._samples)
        mid = len(ordered) // 2
        median = ordered[mid] if len(ordered) % 2 == 1 else (ordered[mid - 1] + ordered[mid]) / 2.0
        ewma = self._ewma if self._ewma is not None else median
        return max(2.0, min(45.0, max(median, ewma)))

    def finalize_reserve_sec(
        self,
        soft_budget: float = TASK_SOFT_BUDGET_SEC,
        *,
        closing_turns: int = 4,
        margin_sec: float = 10.0,
    ) -> float:
        """Dynamic seconds reserved at end of task based on measured turn latency.

        Fast `v-swift` (~6s/turn) -> ~34s reserve (more working time).
        Slow `v-pro` (~14s/turn) -> ~66s reserve (clean finish before 600s hard cap).
        """
        need = closing_turns * self.estimate_sec() + margin_sec
        upper = min(140.0, soft_budget * 0.25)
        return round(max(25.0, min(upper, need)), 1)

    def finalize_threshold_sec(
        self,
        soft_budget: float = TASK_SOFT_BUDGET_SEC,
        *,
        closing_turns: int = 4,
        margin_sec: float = 10.0,
    ) -> float:
        reserve = self.finalize_reserve_sec(soft_budget, closing_turns=closing_turns, margin_sec=margin_sec)
        return round(max(0.0, soft_budget - reserve), 1)

    def min_verifier_sec(self) -> float:
        """Minimum remaining seconds worth spending on an LLM red-team verifier call."""
        return round(max(45.0, 2.5 * self.estimate_sec()), 1)


def is_uncertain_ocr(content: str, *, min_chars: int = 20) -> bool:
    """True when a fast `v-swift` OCR pass shows concrete uncertainty warranting `v-pro` escalation."""
    txt = (content or "").strip()
    if not txt or txt == "(Trống)" or len(txt) < min_chars:
        return True
    if _OCR_UNCERTAIN_RE.search(txt):
        return True
    # Detect malformed markdown tables (inconsistent pipe column counts across >=3 rows).
    pipe_counts: list[int] = []
    for ln in txt.splitlines():
        s = ln.strip()
        if s.startswith("|") and s.endswith("|") and s.count("|") >= 2:
            # Skip separator rows like |---|---|
            cells = [c.strip() for c in s.strip("|").split("|")]
            if all(set(c) <= set("-: ") for c in cells if c):
                continue
            pipe_counts.append(len(cells))
    if len(pipe_counts) >= _BROKEN_TABLE_MIN_ROWS and len(set(pipe_counts)) > 1:
        return True
    return False


class ProgressTracker:
    """Zero-progress cycle detector replacing brittle call-shape streaks.

    Never nags when sequential calls make real progress (new state, write, output,
    or error cleared). Only intervenes when identical `(state_hash, action_sig)`
    edges or identical zero-progress failures repeat within the same progress epoch.
    """

    def __init__(self, *, cooldown_steps: int = 3) -> None:
        self.progress_epoch: int = 0
        self._seen_states: set[str] = set()
        self._seen_edges_in_epoch: set[tuple[str, str, str]] = set()
        self._recent_no_progress: list[tuple[str, str, str, bool]] = []
        self._cooldown = cooldown_steps
        self._last_nudge_step = -100

    def mark_progress(self, *, state_hash: str = "") -> None:
        """Advance progress epoch on verified state mutation, output write, or plan completion."""
        self.progress_epoch += 1
        self._seen_edges_in_epoch.clear()
        self._recent_no_progress.clear()
        self._last_nudge_step = -100
        if state_hash:
            self._seen_states.add(state_hash)

    def observe(
        self,
        step: int,
        kind: str,
        *,
        target: str = "",
        state_hash: str = "",
        ok: bool = True,
        progressed: bool = False,
        action_sig: str = "",
    ) -> str | None:
        """Record one turn and return a nudge only on a verified zero-progress cycle."""
        is_new_state = bool(state_hash) and state_hash not in self._seen_states
        if state_hash:
            self._seen_states.add(state_hash)
        if progressed:
            self.mark_progress(state_hash=state_hash)
            return None
        if is_new_state:
            # First visit to a new screen is forward navigation (no nag),
            # without bumping progress_epoch so earlier A->B edges remain detectable.
            self._recent_no_progress.clear()
            return None

        sig = action_sig or target
        edge = (kind, sig, state_hash)
        revisited_edge = bool(state_hash) and edge in self._seen_edges_in_epoch
        if state_hash:
            self._seen_edges_in_epoch.add(edge)

        self._recent_no_progress.append((kind, sig, state_hash, ok))
        if len(self._recent_no_progress) > 6:
            del self._recent_no_progress[:-6]

        if step - self._last_nudge_step < self._cooldown:
            return None

        if revisited_edge:
            self._last_nudge_step = step
            return (
                f"(Chu trình không tiến triển: thao tác `{kind}` trên cùng trạng thái đã lặp mà không tạo kết quả mới "
                "— đổi cách tiếp cận, dùng tìm kiếm/URL/script hoặc đọc lại trạng thái thật.)"
            )

        if len(self._recent_no_progress) >= 3:
            tail3 = self._recent_no_progress[-3:]
            if all(t[0] == kind and t[1] == sig and not t[3] for t in tail3):
                self._last_nudge_step = step
                return (
                    f"(Lặp lỗi: 3 lượt `{kind}` liên tiếp đều thất bại cùng kiểu "
                    "— dừng thử lại giống cũ, kiểm tra tham số/tài liệu API thật trước khi gọi tiếp.)"
                )
            if state_hash and all(t[2] == state_hash for t in tail3):
                self._last_nudge_step = step
                return (
                    "(Đứng yên: 3 lượt liên tiếp không đổi trạng thái hay tạo dữ liệu mới "
                    "— kiểm tra lại mục tiêu trong `key='plan'` và chuyển hướng xử lý.)"
                )
        return None


def select_turn_model(
    models: dict[str, str],
    *,
    route_mode: str,
    escalate_next: bool,
    consecutive_errors: int,
    saw_image_next: bool,
    visual_detail_needed: bool,
    unproductive_loop: bool,
    last_tool_name: str | None,
    last_tool_args: dict[str, Any] | None,
    finalize_mode: bool = False,
    gui_prefer_pro: bool = False,
    is_gui_surface: bool = False,
) -> tuple[str, bool, bool]:
    """Cascade model router: `v-swift` default, escalate to `v-pro` only on observed uncertainty."""
    mode = (route_mode or "balanced").strip().lower()
    if mode not in ("pro", "balanced", "swift"):
        mode = "balanced"
    if mode == "pro":
        return models["pro"], True, False

    if mode == "swift":
        if escalate_next or consecutive_errors >= 2:
            return models["pro"], True, False
        return models["swift"], False, False

    # Balanced cascade: routine CLI/OCR stay on fast v-swift (120B multimodal);
    # escalate to v-pro on uncertainty, visual detail, or active GUI tasks when enabled.
    if (
        escalate_next
        or consecutive_errors >= 2
        or unproductive_loop
        or (saw_image_next and visual_detail_needed)
        or (gui_prefer_pro and (saw_image_next or is_gui_surface) and last_tool_name is not None and last_tool_name != "extract_vision")
    ):
        return models["pro"], True, False

    if last_tool_name in ("edit_file", "write_file") and consecutive_errors >= 1:
        lp = str((last_tool_args or {}).get("path", "")).lower()
        if lp.endswith(".py"):
            return models["pro"], True, False

    return models["swift"], False, False
