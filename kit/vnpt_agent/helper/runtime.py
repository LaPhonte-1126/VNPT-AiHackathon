"""Task-agnostic runtime primitives shared across all 4 benchmark surfaces.

Replaces scattered boolean flags, overlapping streak counters, Vietnamese regex
parsers, and task-keyword heuristics with 4 small typed mechanisms:
1. `ActionLog`: typed record of read / write / nav / output actions + epoch gate.
2. `OutputReport`: structured output validation result (`hard` vs `soft`).
3. `StallDetector`: single sliding-window pacing/loop detector across surfaces.
4. `format_budget_line`: proportional time-budget indicator (no task keywords).
"""
from __future__ import annotations

import dataclasses
import json
import re
from typing import Any

from .config import TASK_SOFT_BUDGET_SEC

_LEGACY_SOFT_ISSUE_RE = re.compile(
    r"JSON rỗng hoặc mọi danh sách đều rỗng|có \d+ dòng trống ở cuối CSV"
)


@dataclasses.dataclass(slots=True)
class ActionRecord:
    step: int
    tool: str
    kind: str  # "read" | "write" | "nav" | "output" | "meta"
    target: str = ""
    ok: bool = True
    state_hash: str = ""
    batched: bool = False


class ActionLog:
    """Single source of truth for write/readback/output ordering and soft gates."""

    def __init__(self, *, max_records: int = 200) -> None:
        self.records: list[ActionRecord] = []
        self._max_records = max_records
        self.write_epoch: int = 0
        self.warned_output_epoch: int = -1
        self.warned_stale_write_step: int = -1
        self.soft_output_rejects: int = 0
        self._unverified_write: bool = False
        self._write_count: int = 0
        self._last_step_by_kind: dict[str, int] = {}

    def record(
        self,
        step: int,
        tool: str,
        kind: str,
        *,
        target: str = "",
        ok: bool = True,
        state_hash: str = "",
        batched: bool = False,
    ) -> None:
        self.records.append(
            ActionRecord(
                step=step,
                tool=tool,
                kind=kind,
                target=target,
                ok=ok,
                state_hash=state_hash,
                batched=batched,
            )
        )
        if len(self.records) > self._max_records:
            del self.records[: len(self.records) - self._max_records]
        if not ok:
            return
        self._last_step_by_kind[kind] = max(self._last_step_by_kind.get(kind, 0), step)
        if kind == "write":
            if not self._unverified_write:
                self.write_epoch += 1
                self.warned_output_epoch = -1
            self._unverified_write = True
            self._write_count += 1
        elif kind == "read":
            if self._unverified_write:
                self._unverified_write = False
                self.warned_output_epoch = -1

    @property
    def write_count(self) -> int:
        return self._write_count

    @property
    def has_unverified_write(self) -> bool:
        return self._unverified_write

    def last_step(self, kind: str) -> int:
        return self._last_step_by_kind.get(kind, 0)

    def has_stale_output(self) -> bool:
        lw = self.last_step("write")
        lo = self.last_step("output")
        return lw > lo > 0

    def check_output_gate(
        self,
        *,
        elapsed: float,
        soft_budget: float = TASK_SOFT_BUDGET_SEC,
        require_live_readback: bool = False,
    ) -> tuple[str | None, str]:
        """Unified one-shot gate before writing final output across all write tools.

        Returns `(block_message_or_None, passthrough_note)`.
        """
        red_zone = elapsed >= soft_budget * 0.88
        need_warn = self._unverified_write or (
            require_live_readback and red_zone and self._write_count == 0
        )
        if not need_warn:
            return None, ""
        if self.warned_output_epoch != self.write_epoch:
            self.warned_output_epoch = self.write_epoch
            if self._unverified_write:
                return (
                    "CHẶN MỀM ĐỐI CHIẾU TRƯỚC KHI GHI OUTPUT: Có thao tác ghi dữ liệu chưa được đọc lại/xác minh trên hệ thống thật. "
                    "Hãy kiểm tra lại trạng thái hiện tại trên app/API trước khi ghi, và CHỈ ghi các mục đã thực sự cập nhật thành công."
                ), ""
            return (
                f"CHẶN MỀM VÙNG ĐỎ ({int(elapsed)}s/{int(soft_budget)}s): Chưa ghi nhận thao tác ghi nào thành công trên hệ thống thật. "
                "CHỈ ghi kết quả đã xác minh trực tiếp, KHÔNG suy diễn dữ liệu chưa xử lý vào output."
            ), ""
        return None, (
            "\n(Lưu ý: đã cho qua ghi output sau lần nhắc đối chiếu trước trong cùng lượt "
            "— hãy đọc lại trạng thái thật trước khi gọi `finish`.)"
        )

    def should_warn_stale_output(self, *, finalize_mode: bool, remaining_sec: float) -> bool:
        lw = self.last_step("write")
        return bool(
            not finalize_mode
            and remaining_sec > 30.0
            and self.has_stale_output()
            and self.warned_stale_write_step != lw
        )

    def mark_stale_output_warned(self) -> int:
        lw = self.last_step("write")
        self.warned_stale_write_step = lw
        return lw


@dataclasses.dataclass(slots=True)
class OutputReport:
    raw: str
    hard: list[str]
    soft: list[str]


def parse_output_report(raw: str) -> OutputReport:
    """Parse structured `REPORT_JSON=` emitted by `_validate_outputs` (with legacy fallback)."""
    text = raw or ""
    for line in text.splitlines():
        s = line.strip()
        if s.startswith("REPORT_JSON="):
            try:
                obj = json.loads(s[len("REPORT_JSON=") :])
                if isinstance(obj, dict):
                    hard = [str(x) for x in (obj.get("hard") or []) if x]
                    soft = [str(x) for x in (obj.get("soft") or []) if x]
                    return OutputReport(raw=text, hard=hard, soft=soft)
            except ValueError:
                pass
    if "ISSUES:" not in text:
        return OutputReport(raw=text, hard=[], soft=[])
    tail = text.split("ISSUES:", 1)[1].strip()
    hard_f: list[str] = []
    soft_f: list[str] = []
    for part in tail.split(" | "):
        item = part.strip()
        if not item:
            continue
        if _LEGACY_SOFT_ISSUE_RE.search(item):
            soft_f.append(item)
        else:
            hard_f.append(item)
    return OutputReport(raw=text, hard=hard_f, soft=soft_f)


class StallDetector:
    """Single sliding-window detector for repetitive unbatched actions and stalls."""

    def __init__(self, *, cooldown_steps: int = 2) -> None:
        self._window: list[tuple[int, str, str, str, bool]] = []
        self._cooldown = cooldown_steps
        self._last_nudge_step = -100

    def observe(
        self,
        step: int,
        kind: str,
        *,
        target: str = "",
        state_hash: str = "",
        batched: bool = False,
    ) -> str | None:
        """Record one turn's coarse behavior and return a single concise nudge if stalled."""
        self._window.append((step, kind, target, state_hash, batched))
        if len(self._window) > 10:
            self._window.pop(0)
        if step - self._last_nudge_step < self._cooldown:
            return None
        if len(self._window) < 2:
            return None

        # 1) >= 3 consecutive identical (kind, target) with unchanged state_hash
        if len(self._window) >= 3:
            tail3 = self._window[-3:]
            if (
                all(t[1] == kind and t[2] == target for t in tail3)
                and state_hash
                and all(t[3] == state_hash for t in tail3)
            ):
                self._last_nudge_step = step
                return (
                    f"(Nhịp: 3 lượt liên tiếp `{kind}` không đổi trạng thái "
                    "— đổi cách tiếp cận, dùng tìm kiếm/URL/script và lưu trạng thái vào `pin_fact`.)"
                )

        # 2) >= 2 consecutive unbatched nav calls (scroll/page)
        tail2 = self._window[-2:]
        if all(t[1] == "nav" and not t[4] for t in tail2):
            self._last_nudge_step = step
            return (
                "(Nhịp: đã điều hướng/cuộn lẻ 2 lượt liên tiếp "
                "— ưu tiên `scroll_stitch`, `Ctrl+F`, hoặc nhảy thẳng URL/lọc thay vì cuộn dò.)"
            )

        # 3) >= 2 consecutive unbatched single-step actions of the same tool target
        if (
            target in ("gui_click", "cli_bash", "side_tool")
            and all(t[2] == target and not t[4] for t in tail2)
        ):
            self._last_nudge_step = step
            if target == "gui_click":
                return "(Nhịp: đã bấm GUI lẻ 2 lượt liên tiếp — hãy gộp chuỗi thao tác chắc chắn vào `actions=[...]`.)"
            if target == "cli_bash":
                return "(Nhịp: đã gọi lệnh lẻ 2 lượt liên tiếp — gộp vào 1 script `exec_python` hoặc `run_parallel`.)"
            return "(Nhịp: đã gọi công cụ phụ lẻ 2 lượt liên tiếp — ghép song song với thao tác chính để giảm số bước.)"
        return None


def budget_zone(elapsed: float, soft_budget: float = TASK_SOFT_BUDGET_SEC) -> str:
    """Return universal proportional budget zone: 'GREEN' | 'AMBER' | 'RED'."""
    ratio = elapsed / max(1.0, soft_budget)
    if ratio >= 0.88:
        return "RED"
    if ratio >= 0.72:
        return "AMBER"
    return "GREEN"


def finalize_threshold_sec(soft_budget: float = TASK_SOFT_BUDGET_SEC) -> float:
    """Universal finalize threshold (82% of soft budget; e.g. ~443s of 540s)."""
    return round(soft_budget * 0.82, 1)


def format_budget_line(
    step_idx: int,
    elapsed: float,
    *,
    soft_budget: float = TASK_SOFT_BUDGET_SEC,
    max_steps: int = 75,
) -> str:
    """Single proportional 3-zone pacing line shared by all 4 task surfaces."""
    rem = max(0, int(soft_budget - elapsed))
    zone = budget_zone(elapsed, soft_budget)
    if zone == "RED":
        msg = "ĐỎ: dừng mở việc mới — chỉ ghi kết quả ĐÃ xác minh thật vào `/app/output/` (không suy diễn phần chưa làm) rồi gọi `finish` ngay."
    elif zone == "AMBER":
        msg = "VÀNG: bỏ đọc nguồn phụ, gộp phần còn lại theo lô và chuẩn bị đối chiếu kết quả cuối."
    else:
        msg = "XANH: lập kế hoạch ngắn trong `key='plan'`, gộp thao tác theo lô và đọc lại trạng thái thật sau khi ghi."
    return f"[NHỊP: S{step_idx}/{max_steps} | {int(elapsed)}s/{int(soft_budget)}s | còn {rem}s] {msg}"
