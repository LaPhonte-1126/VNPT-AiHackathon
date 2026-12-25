"""Task-agnostic runtime primitives shared across all 4 benchmark surfaces.

Replaces scattered boolean flags, overlapping streak counters, Vietnamese regex
parsers, and task-keyword heuristics with 3 small typed mechanisms:
1. `ActionLog`: typed record of read / write / nav / output actions + epoch gate.
2. `OutputReport`: structured output validation result (`hard` vs `soft`).
3. `format_budget_line`: proportional time-budget indicator (no task keywords).
"""
from __future__ import annotations

import dataclasses
import json
import posixpath
import re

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


def _action_channel(tool: str, target: str) -> str:
    """Coarse verification channel so unrelated file reads do not clear HTTP/GUI write verification."""
    tl = (tool or "").lower()
    tg = (target or "").lower().strip()
    if tl in ("gui_desktop", "x11_gui") or tg.startswith(("gui", "x11")):
        return "gui"
    if tg.startswith(("http://", "https://")) or tg in ("http", "api", "web_api"):
        return "http"
    if tl in ("read_file", "write_file", "edit_file") or tg.startswith("/"):
        return "file"
    return "generic"


class ActionLog:
    """Single source of truth for write/readback/output ordering and soft gates."""

    def __init__(self, *, max_records: int = 200) -> None:
        self.records: list[ActionRecord] = []
        self._max_records = max_records
        self.write_epoch: int = 0
        self.warned_output_epoch: int = -1
        self.warned_stale_write_step: int = -1
        self.soft_output_rejects: int = 0
        self._unverified_channels: set[str] = set()
        self._write_count: int = 0
        self._last_step_by_kind: dict[str, int] = {}

    @property
    def _unverified_write(self) -> bool:
        return bool(self._unverified_channels)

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
        ch = _action_channel(tool, target)
        if kind == "write":
            if not self._unverified_channels:
                self.write_epoch += 1
                self.warned_output_epoch = -1
            self._unverified_channels.add(ch)
            self._write_count += 1
        elif kind == "read" and self._unverified_channels:
            cleared = False
            if ch in self._unverified_channels:
                self._unverified_channels.discard(ch)
                cleared = True
            elif ch != "generic" and "generic" in self._unverified_channels:
                self._unverified_channels.discard("generic")
                cleared = True
            elif ch == "generic" and "generic" in self._unverified_channels:
                self._unverified_channels.discard("generic")
                cleared = True
            if cleared and not self._unverified_channels:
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
        has_gui_activity: bool = False,
    ) -> tuple[str | None, str]:
        """Unified one-shot gate before writing final output across all write tools.

        Returns `(block_message_or_None, passthrough_note)`.
        """
        red_zone = elapsed >= soft_budget * 0.88
        need_warn = self._unverified_write or (
            require_live_readback and red_zone and self._write_count == 0 and not has_gui_activity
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


def is_output_path(path: str) -> bool:
    """Return True iff `path` resolves inside `/app/output/` (POSIX-normalized)."""
    raw = str(path or "").strip().replace("\\", "/")
    if not raw:
        return False
    norm = posixpath.normpath(raw).lower()
    return norm.startswith("/app/output/")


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


def budget_zone(
    elapsed: float,
    soft_budget: float = TASK_SOFT_BUDGET_SEC,
    *,
    finalize_at: float | None = None,
) -> str:
    """Return universal proportional budget zone: 'GREEN' | 'AMBER' | 'RED'."""
    if finalize_at is not None and elapsed >= finalize_at:
        return "RED"
    ratio = elapsed / max(1.0, soft_budget)
    if ratio >= 0.88:
        return "RED"
    if ratio >= 0.72:
        return "AMBER"
    return "GREEN"


def finalize_threshold_sec(soft_budget: float = TASK_SOFT_BUDGET_SEC) -> float:
    """Static fallback finalize threshold (82% of soft budget) when no StepLatencyTracker is active."""
    return round(soft_budget * 0.82, 1)


def format_budget_line(
    step_idx: int,
    elapsed: float,
    *,
    soft_budget: float = TASK_SOFT_BUDGET_SEC,
    max_steps: int = 75,
    finalize_at: float | None = None,
) -> str:
    """Single proportional 3-zone pacing line shared by all 4 task surfaces."""
    rem = max(0, int(soft_budget - elapsed))
    zone = budget_zone(elapsed, soft_budget, finalize_at=finalize_at)
    if zone == "RED":
        msg = "ĐỎ: dừng mở việc mới — chỉ ghi kết quả ĐÃ xác minh thật vào `/app/output/` (không suy diễn phần chưa làm; ghi `0`/`[]` nếu đã xác minh không có mục nào) rồi gọi `finish` ngay."
    elif zone == "AMBER":
        msg = "VÀNG: bỏ đọc nguồn phụ, gộp phần còn lại theo lô và chuẩn bị đối chiếu kết quả cuối."
    else:
        msg = "XANH: lập kế hoạch ngắn trong `key='plan'`, gộp thao tác theo lô và đọc lại trạng thái thật sau khi ghi."
    return f"[NHỊP: S{step_idx}/{max_steps} | {int(elapsed)}s/{int(soft_budget)}s | còn {rem}s] {msg}"
