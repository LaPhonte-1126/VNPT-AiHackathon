"""Closed-loop controller primitives: latency-driven deadline, progress tracking, OCR/model cascade.

Replaces fixed magic-number thresholds (`0.82 * 540`, `2 solo clicks`, blind `GUI_PREFER_PRO`,
blind `high_precision=True` OCR) with feedback driven by real runtime observations.
"""
from __future__ import annotations

import re
from typing import Any

from .config import TASK_SOFT_BUDGET_SEC

_BROKEN_TABLE_MIN_ROWS = 3
_OCR_UNCERTAIN_RE = re.compile(
    r"\[mờ\]|\[không đọc rõ\]|\[nghi ngờ dấu\]|\[khó đọc\]|không thể đọc|không rõ chữ",
    re.IGNORECASE,
)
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


def model_bucket(model_name: str) -> str:
    """Classify a model ID into one of 3 independent latency buckets: pro | flash | swift."""
    low = (model_name or "").lower()
    if "pro" in low:
        return "pro"
    if "flash" in low:
        return "flash"
    return "swift"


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
        key = model_bucket(model_name)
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
        key = model_bucket(model_name)
        buf = self._model_samples.get(key) or []
        base = 32.0 if key == "pro" else 24.0
        cap_hi = 45.0 if key == "pro" else 32.0
        if len(buf) >= 2:
            ordered = sorted(buf)
            p75 = ordered[min(len(ordered) - 1, int(0.75 * (len(ordered) - 1)))]
            est = max(12.0, min(cap_hi, max(base, 2.4 * p75)))
        else:
            est = base
        to_n = self._model_timeouts.get(key, 0)
        if to_n > 0:
            est = min(cap_hi, est + 4.0 * min(2, to_n))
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


def select_turn_decision(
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
    pro_cooldown_active: bool = False,
    gui_first_screen: bool = False,
    gui_large_diff: bool = False,
    prompt_chars: int = 0,
    # Calibrated from empirical p50=20.3K–20.8K chars (ref_pro_100 n=2604, b0014 n=728):
    # ~52–58% of routine turns (>=20K) go to v-flash (60M/day = 40%), remainder to v-swift
    # (50M/day = 33.3%), alongside ~25–28% strategic/hard turns on v-pro (40M/day = 26.7%).
    flash_ctx_threshold_chars: int = 20000,
    has_effort_budget: bool = True,
    force_medium_next: bool = False,
    pro_turns_used: int = 0,
    pro_turn_cap: int = 18,
    remaining_sec: float = 540.0,
    step_idx: int = 0,
    plan_pinned: bool = False,
    xhigh_turns_used: int = 0,
    xhigh_turn_cap: int = 2,
    medium_turns_used: int = 0,
    medium_turn_cap: int = 14,
    medium_finalize_done: bool = False,
    escalate_turns_used: int = 0,
    escalate_turn_cap: int = 10,
    recent_error_count: int = 0,
) -> tuple[str, bool, bool, str, str]:
    """Single source of truth for per-turn model AND reasoning effort selection.

    Returns `(model_id, use_pro_effort, force_tool, reasoning_effort, reason)`.
    Policy (API v1.2 §3.8: 200K TPM / 20 RPM shared, split 6:5:4 =>
    v-flash 60M/day 80K TPM 128K ctx, v-swift 50M/day 66.7K TPM 64K ctx,
    v-pro 40M/day 53.3K TPM 64K ctx; supported efforts on v-pro: low, medium, xhigh):
    - `v-pro` + `xhigh` (capped by `xhigh_turn_cap`, `remaining_sec >= 180s`): long-term upfront
      planning (`step_idx == 1` or `2` without plan) and initial `plan`/`policy` synthesis.
    - `v-pro` + `medium` (capped by `medium_turn_cap`): hard steps (errors, loops, `py_fix`,
      visual detail, GUI transitions, subsequent `plan`/`policy` synthesis, first `finalize_mode`).
    - `v-pro` + `low`: routine live GUI screenshot decisions and cooldown turns.
    - `v-flash` + `low`: long-context turns (`prompt_chars >= flash_ctx_threshold_chars`).
    - `v-swift` + `low`: routine mechanical execution once the plan is established.
    """
    _ = finalize_mode
    mode = (route_mode or "balanced").strip().lower()
    if mode not in ("pro", "balanced", "swift"):
        mode = "balanced"

    is_plan_synthesis = (
        last_tool_name == "pin_fact"
        and str((last_tool_args or {}).get("key") or "").strip().lower() in ("plan", "policy")
    )
    is_initial_plan = step_idx == 1 or (step_idx == 2 and not plan_pinned)
    is_py_fix = bool(
        last_tool_name in ("edit_file", "write_file")
        and consecutive_errors >= 1
        and str((last_tool_args or {}).get("path", "")).lower().endswith(".py")
    )
    is_gui_hard = bool(
        (saw_image_next and visual_detail_needed)
        or (
            is_gui_surface
            and last_tool_name is not None
            and last_tool_name != "extract_vision"
            and (gui_first_screen or gui_large_diff)
        )
    )
    hard_escalate = bool(escalate_next or consecutive_errors >= 2 or unproductive_loop or force_medium_next)
    proactive_xhigh = bool(is_initial_plan or is_plan_synthesis)
    proactive_medium = bool(
        is_initial_plan
        or is_plan_synthesis
        or is_py_fix
        or is_gui_hard
        or (finalize_mode and not medium_finalize_done and remaining_sec >= 90.0)
        or (recent_error_count >= 2 and medium_turns_used < medium_turn_cap)
    )

    def _pick_pro_effort() -> str:
        if (
            has_effort_budget
            and remaining_sec >= 180.0
            and xhigh_turns_used < xhigh_turn_cap
            and proactive_xhigh
        ):
            return "xhigh"
        if (
            has_effort_budget
            and medium_turns_used < medium_turn_cap
            and (hard_escalate or proactive_medium)
        ):
            return "medium"
        return "low"

    if mode == "pro":
        return models["pro"], True, False, _pick_pro_effort(), "mode_pro"

    if mode == "swift":
        hard_error_ceiling = max(pro_turn_cap + 4, 22)
        if (
            consecutive_errors >= 2
            and pro_turns_used < hard_error_ceiling
        ) or (
            escalate_next
            and (
                consecutive_errors >= 2
                or escalate_turns_used < escalate_turn_cap
            )
            and pro_turns_used < hard_error_ceiling
        ):
            return models["pro"], True, False, _pick_pro_effort(), "swift_escalate"
        return models["swift"], False, False, "low", "mode_swift"

    pro_reason = ""
    hard_error_ceiling = max(pro_turn_cap + 4, 22)
    if (
        pro_cooldown_active
        and pro_turns_used < pro_turn_cap
        and escalate_turns_used < escalate_turn_cap
    ):
        pro_reason = "pro_cooldown"
    elif escalate_next:
        if consecutive_errors < 2 and escalate_turns_used >= escalate_turn_cap:
            pro_reason = ""
        elif consecutive_errors >= 2 and pro_turns_used >= hard_error_ceiling:
            pro_reason = ""
        else:
            pro_reason = "escalate"
    if not pro_reason and consecutive_errors >= 2 and pro_turns_used < hard_error_ceiling:
        pro_reason = "errors"
    elif (
        not pro_reason
        and recent_error_count >= 2
        and pro_turns_used < hard_error_ceiling
        and escalate_turns_used < escalate_turn_cap
    ):
        pro_reason = "errors"
    elif not pro_reason and unproductive_loop:
        pro_reason = "loop"
    elif not pro_reason and saw_image_next and visual_detail_needed:
        pro_reason = "visual_detail"
    elif not pro_reason and is_gui_surface and saw_image_next and last_tool_name is not None and last_tool_name != "extract_vision":
        # Empirical evidence (verify_arch_gui vs verify_final_gui): gateway adds ~10.5s/turn
        # to all models, so keeping screenshot-driven GUI turns on v-swift increases steps,
        # tokens, and loops. Use v-pro (effort=low by default) whenever deciding from a live
        # GUI screenshot, while non-image GUI-task turns (read/bash/output) stay on v-swift.
        pro_reason = "gui_screen_vision"
    elif is_gui_surface and last_tool_name is not None and last_tool_name != "extract_vision" and (gui_first_screen or gui_large_diff):
        pro_reason = "gui_transition"
    elif gui_prefer_pro and (saw_image_next or is_gui_surface) and last_tool_name is not None and last_tool_name != "extract_vision":
        pro_reason = "gui_prefer_pro"
    elif not pro_reason and last_tool_name == "exec_python" and pro_turns_used < pro_turn_cap and remaining_sec >= 60.0:
        pro_reason = "pro_py_step"
    elif last_tool_name in ("edit_file", "write_file") and consecutive_errors >= 1:
        lp = str((last_tool_args or {}).get("path", "")).lower()
        if lp.endswith(".py"):
            pro_reason = "py_fix"
    elif (
        is_initial_plan
        and pro_turns_used < pro_turn_cap
        and remaining_sec >= 75.0
    ):
        pro_reason = "pro_initial_plan"
    elif (
        last_tool_name == "pin_fact"
        and str((last_tool_args or {}).get("key") or "").strip().lower() in ("plan", "policy")
        and pro_turns_used < pro_turn_cap
        and remaining_sec >= 75.0
    ):
        # Bounded semantic checkpoint: synthesize strategy/script with v-pro immediately
        # after pinning rules/plan, subject to cap & deadline guard.
        pro_reason = "pro_post_plan"
    elif (
        finalize_mode
        and pro_turns_used < pro_turn_cap
        and remaining_sec >= 45.0
    ):
        pro_reason = "pro_finalize"

    if pro_reason:
        if pro_reason == "pro_py_step":
            effort = "medium" if (consecutive_errors >= 1 or recent_error_count >= 1) else "low"
        else:
            effort = _pick_pro_effort()
        return models["pro"], True, False, effort, pro_reason

    flash_model = models.get("flash") or ""
    if (
        flash_model
        and prompt_chars >= flash_ctx_threshold_chars
        and last_tool_name in (None, "read_file", "run_bash")
        and not str((last_tool_args or {}).get("path") or "").replace("\\", "/").startswith(("/tmp/work/ocr/", "/app/output/"))
    ):
        # Restrict non-thinking v-flash to read/discovery/OCR turns; compute/write scripts stay on v-swift/v-pro.
        return flash_model, False, True, "low", "flash_long_ctx"

    return models["swift"], False, False, "low", "swift_default"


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
    pro_cooldown_active: bool = False,
    gui_first_screen: bool = False,
    gui_large_diff: bool = False,
    prompt_chars: int = 0,
    flash_ctx_threshold_chars: int = 20000,
    escalate_turns_used: int = 0,
    escalate_turn_cap: int = 10,
    pro_turns_used: int = 0,
    pro_turn_cap: int = 18,
    remaining_sec: float = 540.0,
    step_idx: int = 0,
    plan_pinned: bool = False,
    xhigh_turns_used: int = 0,
    xhigh_turn_cap: int = 2,
    medium_turns_used: int = 0,
    medium_turn_cap: int = 14,
    medium_finalize_done: bool = False,
    recent_error_count: int = 0,
) -> tuple[str, bool, bool]:
    """Backward-compatible 3-tuple wrapper around `select_turn_decision`."""
    m, use_pro, force_tool, _, _ = select_turn_decision(
        models,
        route_mode=route_mode,
        escalate_next=escalate_next,
        consecutive_errors=consecutive_errors,
        saw_image_next=saw_image_next,
        visual_detail_needed=visual_detail_needed,
        unproductive_loop=unproductive_loop,
        last_tool_name=last_tool_name,
        last_tool_args=last_tool_args,
        finalize_mode=finalize_mode,
        gui_prefer_pro=gui_prefer_pro,
        is_gui_surface=is_gui_surface,
        pro_cooldown_active=pro_cooldown_active,
        gui_first_screen=gui_first_screen,
        gui_large_diff=gui_large_diff,
        prompt_chars=prompt_chars,
        flash_ctx_threshold_chars=flash_ctx_threshold_chars,
        escalate_turns_used=escalate_turns_used,
        escalate_turn_cap=escalate_turn_cap,
        pro_turns_used=pro_turns_used,
        pro_turn_cap=pro_turn_cap,
        remaining_sec=remaining_sec,
        step_idx=step_idx,
        plan_pinned=plan_pinned,
        xhigh_turns_used=xhigh_turns_used,
        xhigh_turn_cap=xhigh_turn_cap,
        medium_turns_used=medium_turns_used,
        medium_turn_cap=medium_turn_cap,
        medium_finalize_done=medium_finalize_done,
        recent_error_count=recent_error_count,
    )
    return m, use_pro, force_tool
