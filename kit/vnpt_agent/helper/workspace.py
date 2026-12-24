"""Compact per-task workspace index rendered into the prompt tail."""
from __future__ import annotations

import difflib
import re
from dataclasses import dataclass, field
from typing import Any

from .config import URL_RE
from .guards import _is_soft_html_or_api_error

@dataclass
class WorkspaceIndex:
    """Zero-token structured memory rendered transiently at the end of each prompt."""

    files: dict[str, str] = field(default_factory=dict)
    overflows: list[str] = field(default_factory=list)
    pin_keys: list[str] = field(default_factory=list)
    mutations: list[str] = field(default_factory=list)
    gui_clicks: list[str] = field(default_factory=list)
    gui_noops: list[str] = field(default_factory=list)
    ocr_files: list[str] = field(default_factory=list)
    blocked_hosts: list[str] = field(default_factory=list)
    env_hint: str = ""
    ledger: list[str] = field(default_factory=list)
    app_files: list[str] = field(default_factory=list)

    def record_ocr_file(self, src_path: str, saved_path: str) -> None:
        base = src_path.rsplit("/", 1)[-1] or src_path
        entry = f"{base}->{saved_path}"
        if entry not in self.ocr_files:
            self.ocr_files.append(entry)
            if len(self.ocr_files) > 8:
                self.ocr_files.pop(0)

    def record_blocked_host(self, host: str) -> None:
        h = (host or "").strip()
        if h and h not in self.blocked_hosts:
            self.blocked_hosts.append(h)
            if len(self.blocked_hosts) > 6:
                self.blocked_hosts.pop(0)

    def record_action(self, step_idx: int, summary: str) -> None:
        s = re.sub(r"\s+", " ", (summary or "").strip())[:115]
        if not s:
            return
        self.ledger.append(f"b{step_idx}: {s}")
        if len(self.ledger) > 30:
            self.ledger.pop(0)

    def suggest_similar_paths(self, err_text: str) -> str:
        """Suggest up to 2 close real paths when a command hits FileNotFoundError."""
        pool = list(dict.fromkeys([*self.app_files, *self.files.keys()]))
        if not pool:
            return ""
        cand_re = re.compile(r"['\"]?(/[^\s'\"]+\.[A-Za-z0-9]{1,8}|[A-Za-z0-9_.\-]+\.[A-Za-z0-9]{1,8})['\"]?")
        bad = [m.group(1) for m in cand_re.finditer(err_text or "")]
        if not bad:
            return ""
        by_base: dict[str, list[str]] = {}
        for p in pool:
            by_base.setdefault(p.rsplit("/", 1)[-1], []).append(p)
        hits: list[str] = []
        for token in bad[:3]:
            if "/" in token:
                for real in difflib.get_close_matches(token, pool, n=2, cutoff=0.55):
                    if real not in hits:
                        hits.append(real)
            base = token.rsplit("/", 1)[-1]
            matches = difflib.get_close_matches(base, list(by_base.keys()), n=2, cutoff=0.55)
            for mk in matches:
                for real in by_base[mk]:
                    if real not in hits:
                        hits.append(real)
        if not hits:
            return ""
        return f"\nGỢI Ý TỆP GẦN GIỐNG: {', '.join(hits[:2])}"

    def record_file(self, path: str, note: str) -> None:
        p = path.strip()
        if not p:
            return
        self.files[p] = note
        if len(self.files) > 12:
            oldest = next(iter(self.files))
            self.files.pop(oldest, None)

    def sync_real_files(self, paths: list[str], step_idx: int) -> None:
        """Replace bash-discovered files with ground-truth directory snapshot."""
        cleaned: list[str] = []
        for raw in paths:
            p = raw.strip()
            if not p or p.endswith("/"):
                continue
            base = p.rsplit("/", 1)[-1]
            if base in ("vnpt_kit.py", "transcript.jsonl") or base.startswith("cmd_out_"):
                continue
            cleaned.append(p)
        for p in cleaned[:12]:
            self.record_file(p, f"b{step_idx}")

    def file_hint(self) -> str:
        if not self.files:
            return ""
        recent = ", ".join(list(self.files.keys())[-10:])
        return f"\nGỢI Ý TỆP ĐANG CÓ: {recent}"

    def record_overflow(self, path: str, chars: int) -> None:
        entry = f"{path} (~{chars}B)"
        if entry not in self.overflows:
            self.overflows.append(entry)
            if len(self.overflows) > 6:
                self.overflows.pop(0)

    def record_pin_key(self, key: str) -> None:
        k = key.strip().lower() or "(mặc định)"
        if k not in self.pin_keys:
            self.pin_keys.append(k)
            if len(self.pin_keys) > 10:
                self.pin_keys.pop(0)

    def record_mutation(self, step_idx: int, cmd: str, rc: int, output: str | None = None) -> None:
        if rc != 0:
            return
        if output is not None and _is_soft_html_or_api_error(rc, output):
            return
        m = URL_RE.search(cmd)
        label = m.group(0)[:70] if m else re.sub(r"\s+", " ", cmd.strip())[:70]
        entry = f"bước {step_idx}: {label}"
        self.mutations.append(entry)
        if len(self.mutations) > 8:
            self.mutations.pop(0)

    def record_gui_click(
        self,
        step_idx: int,
        args: dict[str, Any],
        *,
        outcome: str = "",
        is_noop_or_loop: bool = False,
        state_pair: str = "",
    ) -> str | None:
        raw_actions = args.get("actions")
        seq = [a for a in raw_actions if isinstance(a, dict)] if isinstance(raw_actions, list) and raw_actions else [args]
        act_aliases = {
            "left_click": "click",
            "right_click": "right_click",
            "middle_click": "middle_click",
            "doubleclick": "double_click",
        }
        labels: list[str] = []
        for item in seq:
            raw_act = str(item.get("type") or item.get("action") or "screenshot").strip().lower()
            act = act_aliases.get(raw_act, raw_act)
            if act in ("click", "right_click", "middle_click", "double_click", "move", "drag", "scroll"):
                x, y = item.get("x", "?"), item.get("y", "?")
                extra = f",dy={item.get('dy')}" if act == "scroll" and item.get("dy") is not None else ""
                labels.append(f"{act}({x},{y}{extra})")
            elif act == "key":
                ks = item.get("keys")
                if isinstance(ks, list) and ks:
                    k_lbl = "+".join(str(k) for k in ks[:3])
                else:
                    k_lbl = str(item.get("key") or ks or "?")[:20]
                labels.append(f"key({k_lbl})")
            elif act == "type":
                t_lbl = re.sub(r"\s+", " ", str(item.get("text") or ""))[:16]
                labels.append(f"type('{t_lbl}')")
            elif act in ("wait", "screenshot"):
                labels.append(act)
            elif act:
                labels.append(act[:20])
        if not labels:
            return None
        act_desc = labels[0] if len(labels) == 1 else f"[{','.join(labels[:3])}{'…' if len(labels) > 3 else ''}]"
        suffix = f" => {outcome}" if outcome else ""
        entry = f"b{step_idx}:{act_desc}{suffix}"
        self.gui_clicks.append(entry)
        if len(self.gui_clicks) > 10:
            self.gui_clicks.pop(0)
        if is_noop_or_loop:
            tag = f"[{state_pair}]" if state_pair else f"[{outcome[:16]}]" if outcome else ""
            noop_entry = f"{act_desc}{tag}"
            if noop_entry in self.gui_noops:
                self.gui_noops.remove(noop_entry)
            self.gui_noops.append(noop_entry)
            if len(self.gui_noops) > 8:
                self.gui_noops.pop(0)
        return entry

    def render(self) -> str:
        header = "[CHỈ MỤC HIỆN TẠI — tự động cập nhật]"
        env_line = f"- Môi trường: {self.env_hint}" if self.env_hint else ""
        sections: list[tuple[str, list[str], str]] = []
        if self.files:
            sections.append((
                "- Tệp đã tạo/sửa: ",
                [f"{k} ({v})" for k, v in list(self.files.items())[-8:]],
                ", ",
            ))
        if self.overflows:
            sections.append((
                "- Output dài đã lưu (dùng read_file/grep/python3, KHÔNG cat): ",
                list(self.overflows[-4:]),
                ", ",
            ))
        if self.pin_keys:
            sections.append(("- Khóa pin_fact đang giữ: ", list(self.pin_keys), ", "))
        if self.mutations:
            sections.append((
                "- Thao tác ghi đã chạy (không lặp lại): ",
                list(self.mutations[-5:]),
                "; ",
            ))
        if self.ocr_files:
            sections.append((
                "- Ảnh đã OCR (tra cứu /tmp/vnpt_ocr, KHÔNG OCR lặp): ",
                list(self.ocr_files[-6:]),
                ", ",
            ))
        if self.blocked_hosts:
            sections.append((
                "- Host bị chặn HTTP trực tiếp (dùng gui_desktop): ",
                list(self.blocked_hosts[-4:]),
                ", ",
            ))
        if self.gui_noops:
            sections.append((
                "- GUI không đổi/lặp (TRÁNH lặp lại): ",
                list(self.gui_noops[-6:]),
                "; ",
            ))
        if self.gui_clicks:
            sections.append(("- Lịch sử GUI gần nhất: ", list(self.gui_clicks[-6:]), "; "))
        if not env_line and not sections:
            return ""

        def render_lines() -> list[str]:
            lines = [header]
            if env_line:
                lines.append(env_line)
            for prefix, items, sep in sections:
                if items:
                    lines.append(prefix + sep.join(items))
            return lines

        # Cap dynamic sections while preserving env_line, mutations, blocked_hosts and GUI state.
        evict_order = [
            "- Output dài đã lưu (dùng read_file/grep/python3, KHÔNG cat): ",
            "- Khóa pin_fact đang giữ: ",
            "- Tệp đã tạo/sửa: ",
            "- Ảnh đã OCR (tra cứu /tmp/vnpt_ocr, KHÔNG OCR lặp): ",
            "- Lịch sử GUI gần nhất: ",
            "- GUI không đổi/lặp (TRÁNH lặp lại): ",
            "- Host bị chặn HTTP trực tiếp (dùng gui_desktop): ",
            "- Thao tác ghi đã chạy (không lặp lại): ",
        ]
        while True:
            text = "\n".join(render_lines())
            if len(text) <= 1300:
                return text
            multi = [s for s in sections if len(s[1]) > 1]
            if multi:
                # Evict lowest-priority section first (lower index in evict_order).
                target = min(multi, key=lambda s: (evict_order.index(s[0]) if s[0] in evict_order else 99, -(len(s[0]) + sum(len(x) for x in s[1]))))
                target[1].pop(0)
                continue
            non_empty = [s for s in sections if s[1]]
            if not non_empty:
                return text
            victim = min(non_empty, key=lambda s: evict_order.index(s[0]) if s[0] in evict_order else 99)
            victim[1].clear()
