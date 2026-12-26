"""Compact per-task workspace index rendered into the prompt tail."""
from __future__ import annotations

import difflib
import json
import re
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import parse_qsl, urlsplit, urlunsplit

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
    missing_packages: list[str] = field(default_factory=list)
    verified_endpoints: dict[str, dict[str, Any]] = field(default_factory=dict)
    schemas: dict[str, str] = field(default_factory=dict)
    dead_probes: dict[str, str] = field(default_factory=dict)
    pin_summaries: dict[str, str] = field(default_factory=dict)
    plan_states: dict[str, dict[str, Any]] = field(default_factory=dict)
    output_files: dict[str, str] = field(default_factory=dict)

    def set_missing_packages(self, pkgs: list[str]) -> None:
        self.missing_packages = list(dict.fromkeys(str(p).strip() for p in pkgs if str(p).strip()))

    @staticmethod
    def _canonical_endpoint(method: str, url: str) -> str:
        method = (method or "GET").strip().upper()
        raw = (url or "").strip()
        if not raw:
            return f"{method} /"
        parts = urlsplit(raw)
        path = parts.path or "/"
        keep = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if k.lower() in {"m", "action"}]
        query = "&".join(f"{k}={v}" if v else k for k, v in keep)
        target = urlunsplit((parts.scheme, parts.netloc, path, query, "")) if parts.scheme or parts.netloc else path + (f"?{query}" if query else "")
        return f"{method} {target}"

    def record_endpoint(
        self,
        method: str,
        url: str,
        *,
        status: int = 0,
        fields: list[str] | None = None,
        count: int = 1,
        step_idx: int = 0,
        source: str = "",
    ) -> None:
        key = self._canonical_endpoint(method, url)
        prev = self.verified_endpoints.get(key, {})
        self.verified_endpoints[key] = {
            "status": int(status or prev.get("status", 0)),
            "fields": list(dict.fromkeys([*prev.get("fields", []), *(fields or [])])),
            "count": max(int(count or 1), int(prev.get("count", 0))),
            "last_step": max(int(step_idx or 0), int(prev.get("last_step", 0))),
            "source": source or str(prev.get("source", "")),
        }

    def record_schema(self, source: str, summary: str) -> None:
        key = re.sub(r"\s+", " ", (source or "").strip())[:100]
        value = re.sub(r"\s+", " ", (summary or "").strip())[:160]
        if not key or not value:
            return
        self.schemas[key] = value

    def record_dead_probe(self, signature: str, hint: str = "") -> None:
        key = re.sub(r"\s+", " ", (signature or "").strip())[:120]
        if not key:
            return
        self.dead_probes[key] = re.sub(r"\s+", " ", (hint or "").strip())[:120]

    def record_pin_key(self, key: str, summary: str = "") -> None:
        k = key.strip().lower() or "(mặc định)"
        if k not in self.pin_keys:
            self.pin_keys.append(k)
        if summary:
            self.pin_summaries[k] = re.sub(r"\s+", " ", summary.strip())[:150]

    def remove_pin_key(self, key: str) -> None:
        k = key.strip().lower() or "(mặc định)"
        self.pin_keys = [item for item in self.pin_keys if item != k]
        self.pin_summaries.pop(k, None)

    def update_plan_states(self, plans: list[dict[str, Any]]) -> None:
        for plan in plans:
            if not isinstance(plan, dict):
                continue
            name = str(plan.get("key") or plan.get("id") or plan.get("name") or plan.get("path") or f"plan-{len(self.plan_states)+1}")
            keys = ("total", "actionable", "done_verified", "written_unverified", "pending", "skipped", "failed", "pending_ids")
            state = {k: plan.get(k, 0 if k != "pending_ids" else []) for k in keys}
            state["pending_ids"] = list(state["pending_ids"] or [])[:20]
            self.plan_states[name] = state

    def record_output_file(self, path: str, status: str) -> None:
        p = (path or "").strip()
        if p.startswith("/app/output/"):
            self.output_files[p] = re.sub(r"\s+", " ", (status or "").strip())[:120]

    def ingest_tool_output(self, step_idx: int, tool_name: str, raw_args: str, output: str) -> None:
        text = output or ""
        error_payload = bool(
            re.search(r"(?im)^\s*exit_code=(?!0\b)-?\d+\b", text)
            or re.search(r"(?im)^\s*HTTP(?:/\d+(?:\.\d+)?)?\s+[45]\d{2}\b", text)
            or re.search(r"(?i)['\"]?status(?:_code)?['\"]?\s*[:=]\s*['\"]?[45]\d\d\b", text)
            or re.search(r"(?i)['\"](?:error|errors|exception)['\"]\s*:", text)
            or re.search(r"(?im)^\s*(?:traceback|exception|error)\s*[:(]", text)
        )
        # Form tags are a stable cross-tool signal, independent of tool naming.
        if not error_payload:
            for form in re.findall(r"<form\b([^>]*)>(.*?)</form\s*>", text, re.I | re.S):
                attrs, body = form
                am = re.search(r"\baction\s*=\s*['\"]?([^\s'\">]+)", attrs, re.I)
                mm = re.search(r"\bmethod\s*=\s*['\"]?([^\s'\">]+)", attrs, re.I)
                fields = list(dict.fromkeys(re.findall(r"\bname\s*=\s*['\"]([^'\"]+)", body, re.I)))
                self.record_endpoint(mm.group(1) if mm else "GET", am.group(1) if am else "/", fields=fields, step_idx=step_idx, source=tool_name)
            for match in re.finditer(r"\b(POST|PUT|PATCH|DELETE)\s+(https?://[^\s\])},;]+|/[^\s\])},;]+).*?\bHTTP\s+(2\d\d)\b", text, re.I):
                self.record_endpoint(match.group(1), match.group(2), status=int(match.group(3)), step_idx=step_idx, source=tool_name)
        tool_key = (tool_name or "").lower()
        if not error_payload and ("discover_write_endpoints" in tool_key or "http_forms" in tool_key):
            for match in re.finditer(r"\b(POST|PUT|PATCH|DELETE|GET)\s+((?:https?://|/)[^\s,;)}]+)(?:[^\n]{0,120}?\bfields?\s*[:=]\s*([^\n]+))?", text, re.I):
                fields = [x.strip(" `[]'") for x in re.split(r"[,|\s]+", match.group(3) or "") if x.strip(" `[]'")]
                self.record_endpoint(match.group(1), match.group(2), fields=fields, step_idx=step_idx, source=tool_name)
        for line in text.splitlines():
            status_line = re.match(r"\s*HTTP(?:/\d+(?:\.\d+)?)?\s+(404|405)\b[^\n]*", line, re.I)
            request_error = re.match(r"\s*(?:exit_code=-?[1-9]\d*|(?:ERROR|FAILED|PROBE)\b).*?\b(404|405)\b.*?((?:https?://|/)[^\s\])},;]+)", line, re.I)
            match = status_line or request_error
            if match:
                path_source = re.sub(r"^\s*HTTP/\d+(?:\.\d+)?\s+\d{3}\b", "", line, flags=re.I)
                path = re.search(r"(?:https?://|/)[^\s\])},;]+", path_source)
                if path:
                    self.record_dead_probe(f"HTTP {match.group(1)} {path.group(0)}", "Do not repeat this failed path/method")
        for match in re.finditer(r"KeyError:\s*['\"]([^'\"]+)", text):
            self.record_dead_probe(f"KeyError: {match.group(1)}", "Field is absent")
        for match in re.finditer(r"ModuleNotFoundError:\s*No module named ['\"]([^'\"]+)", text):
            pkg = match.group(1)
            self.set_missing_packages([*self.missing_packages, pkg])
            self.record_dead_probe(f"missing package: {pkg}", "Unavailable in container")
        for match in re.finditer(r"(?:columns|headers|fields|keys)\s*[:=]\s*([^\n]{1,180})", text, re.I):
            self.record_schema(tool_name or "output", match.group(1))
        for match in re.finditer(r"\b(?:sheet|worksheet|rows|row_count|total_rows)\s*[:=]\s*([^\n]{1,140})", text, re.I):
            self.record_schema(tool_name or "output", match.group(0))
        for match in re.finditer(r"<th\b[^>]*>(.*?)</th\s*>", text, re.I | re.S):
            headers = [re.sub(r"<[^>]+>", "", x).strip() for x in re.findall(r"<th\b[^>]*>(.*?)</th\s*>", text, re.I | re.S)]
            if headers:
                self.record_schema(tool_name or "table", "columns=" + ",".join(headers[:20]))
                break
        try:
            payload = text.strip()
            if payload.startswith("exit_code=0\n"):
                payload = payload.split("\n", 1)[1]
            parsed = json.loads(payload)
        except (ValueError, TypeError):
            parsed = None
        if isinstance(parsed, (dict, list)):
            root_keys = list(parsed)[:20] if isinstance(parsed, dict) else sorted({str(k) for row in parsed[:20] if isinstance(row, dict) for k in row})
            self.record_schema(tool_name or "json", "keys=" + ",".join(str(k) for k in root_keys))
            queue: list[tuple[Any, int]] = [(parsed, 0)]
            if not error_payload:
                for _ in range(3):
                    nested: list[tuple[Any, int]] = []
                    for value, inherited_status in queue:
                        if isinstance(value, dict):
                            method = value.get("method") or value.get("http_method")
                            endpoint = value.get("action") or value.get("url") or value.get("endpoint") or value.get("path")
                            status = value.get("status") or value.get("status_code") or 0
                            try:
                                status = int(status) or inherited_status
                            except (TypeError, ValueError):
                                status = inherited_status
                            if method and endpoint and status < 400:
                                raw_fields = value.get("fields") or value.get("inputs") or []
                                if isinstance(raw_fields, dict):
                                    raw_fields = list(raw_fields)
                                fields = [str(x.get("name") or x) if isinstance(x, dict) else str(x) for x in raw_fields] if isinstance(raw_fields, list) else []
                                verified_status = status if 200 <= status < 300 else 0
                                self.record_endpoint(str(method), str(endpoint), status=verified_status, fields=fields, step_idx=step_idx, source=tool_name)
                            nested.extend((x, status) for x in value.values() if isinstance(x, (dict, list)))
                        elif isinstance(value, list):
                            nested.extend((x, inherited_status) for x in value[:20] if isinstance(x, (dict, list)))
                    queue = nested[:60]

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
            if base in ("vnpt_kit.py", "history.jsonl") or base.startswith("cmd_"):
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

    def render(self, max_chars: int = 2400) -> str:
        header = "[TRẠNG THÁI CÔNG VIỆC — tự động cập nhật]"
        core: list[str] = []
        secondary: list[str] = []
        hint = self.env_hint.strip()
        extra_pkgs = [
            p for p in self.missing_packages
            if not re.search(rf"(?<![A-Za-z0-9_.-]){re.escape(p)}(?![A-Za-z0-9_.-])", hint)
        ]
        env = "; ".join(x for x in [hint, ("thiếu package: " + ", ".join(extra_pkgs)) if extra_pkgs else ""] if x)
        if env:
            core.append(f"- Môi trường: {env}")
        for name, state in self.plan_states.items():
            pending_ids = ",".join(str(x) for x in state.get("pending_ids", []))
            done = int(state.get("done_verified", 0) or 0)
            total = int(state.get("total", 0) or 0)
            core.append(f"- Kế hoạch {name}: {done}/{total} hoàn tất; pending_ids=[{pending_ids}]")
        pins = [f"{k}: {self.pin_summaries[k]}" if self.pin_summaries.get(k) else k for k in self.pin_keys]
        if pins:
            core.append("- Pin: " + "; ".join(pins))
        verified = {key: value for key, value in self.verified_endpoints.items() if 200 <= int(value.get("status", 0) or 0) < 300}
        discovered = {key: value for key, value in self.verified_endpoints.items() if key not in verified}
        if verified:
            endpoints = "; ".join(
                f"{key} ({value.get('status', 0)}; fields={','.join(value.get('fields', []))}; n={value.get('count', 1)})"
                for key, value in verified.items()
            )
            core.append("- Endpoint đã xác minh: " + endpoints)
        if discovered:
            endpoints = "; ".join(
                f"{key} (status={value.get('status', 0)}; fields={','.join(value.get('fields', []))})"
                for key, value in discovered.items()
            )
            core.append("- Endpoint đã phát hiện, chưa xác minh: " + endpoints)
        if self.schemas:
            core.append("- Schema: " + "; ".join(f"{k}: {v}" if v else k for k, v in self.schemas.items()))
        if self.output_files:
            if len(self.output_files) <= 6:
                core.append("- Output: " + "; ".join(f"{k}: {v}" if v else k for k, v in self.output_files.items()))
            else:
                out_parts: list[str] = []
                ans_key = "/app/output/answer.json"
                if ans_key in self.output_files:
                    st = self.output_files[ans_key]
                    out_parts.append(f"{ans_key}: {st}" if st else ans_key)
                dir_counts: dict[str, int] = {}
                samples: list[str] = []
                for p in self.output_files:
                    if p == ans_key:
                        continue
                    rel = p[len("/app/output/"):] if p.startswith("/app/output/") else p
                    top = rel.split("/", 1)[0] + "/" if "/" in rel else "(root)"
                    dir_counts[top] = dir_counts.get(top, 0) + 1
                    if len(samples) < 2:
                        samples.append(rel)
                dir_desc = ", ".join(f"{k}:{v}" for k, v in sorted(dir_counts.items())[:4])
                out_parts.append(f"{len(self.output_files)} tệp" + (f" ({dir_desc})" if dir_desc else ""))
                if samples:
                    out_parts.append("vd: " + ", ".join(samples))
                core.append("- Output: " + "; ".join(out_parts))
        if self.dead_probes:
            core.append("- Probe lỗi: " + "; ".join(f"{k}: {v}" if v else k for k, v in self.dead_probes.items()))
        non_out_files = [f"{k} ({v})" for k, v in self.files.items() if k not in self.output_files]
        for prefix, items, sep in (
            ("- Host bị chặn: ", self.blocked_hosts, ", "), ("- GUI lặp: ", self.gui_noops, "; "),
            ("- Lịch sử GUI: ", self.gui_clicks, "; "), ("- Ghi đã chạy: ", self.mutations, "; "),
            ("- OCR: ", self.ocr_files, ", "), ("- Tệp: ", non_out_files, ", "),
            ("- Output dài: ", self.overflows, ", "),
        ):
            if items:
                secondary.append(prefix + sep.join(items))
        lines = [header, *core, *secondary]
        text = "\n".join(lines)
        cap = max(0, int(max_chars))
        while len(text) > cap and secondary:
            secondary.pop()
            text = "\n".join([header, *core, *secondary])
        if len(text) > cap:
            # Clip the core as a last resort while keeping every durable category represented.
            room = max(0, cap - len(header) - 1)
            body = "\n".join(core)
            text = header[:cap] if cap <= len(header) else header + "\n" + body[:room]
        return text
