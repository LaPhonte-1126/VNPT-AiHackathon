"""Thin Harbor entrypoint for the VNPT builder agent."""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import pathlib
import shlex
import sys
import tarfile
import tempfile
import time
from typing import Any

from harbor.agents.base import AgentCapabilities, BaseAgent
from harbor.agents.terminus_2.terminus_2 import Terminus2
from harbor.environments.base import BaseEnvironment
from harbor.models.agent.context import AgentContext
from openai import APIError, APITimeoutError, AsyncOpenAI, RateLimitError

from . import llm
from .context import (
    StateCard,
    compact_messages,
    estimate_tokens,
    filter_long_output_with_flash,
    format_history_line,
    summarize_dropped_with_flash,
)
from .guards import extract_cached_tokens, extract_required_vn_labels
from .gui import GuiState
from .kit_py import VNPT_KIT_PY
from .skills import SKILL_KEYS, detect_runtime_skills, render_skill_block, select_skills
from .tools import (
    RunCtx,
    _action_target,
    build_system_prompt,
    build_tool_schemas,
    dispatch_tool,
    extract_expected_json_keys,
    extract_expected_outputs,
    extract_protected_dirs,
    find_missing_outputs,
)
from .trajectory import TrajectoryWriter


CONTAINER_PREINSTALL_SPECS = (
    ("requests", "requests"),
    ("openpyxl", "openpyxl"),
    ("pillow", "PIL"),
    ("beautifulsoup4", "bs4"),
    ("lxml", "lxml"),
    ("pypdf", "pypdf"),
    ("pdfplumber", "pdfplumber"),
    ("python-docx", "docx"),
    ("chardet", "chardet"),
    ("pyyaml", "yaml"),
    ("pandas", "pandas"),
)


class VNPTBuilderAgent(BaseAgent):
    MODEL_CONNECTION = Terminus2.MODEL_CONNECTION
    capabilities = AgentCapabilities(base_url=True)

    @staticmethod
    def name() -> str:
        return "vnpt-builder"

    @staticmethod
    def version() -> str:
        return "5.1.1"

    def _agent_env(self, key: str, default: str = "") -> str:
        """Read config env var honoring Harbor `--ae` (`extra_env`) before host `os.environ`."""
        val = self._get_env(key) if (hasattr(self, "_extra_env") and hasattr(self, "_get_env")) else None
        if val is None:
            val = os.environ.get(key)
        return default if val is None else str(val)

    async def setup(self, environment: BaseEnvironment) -> None:
        if self._agent_env("VNPT_SKIP_PREINSTALL", "").strip().lower() in ("1", "true", "yes"):
            return
        modules = [module for _, module in CONTAINER_PREINSTALL_SPECS]
        probe = "import importlib.util,json;print(json.dumps([m for m in " + repr(modules) + " if importlib.util.find_spec(m) is None]))"
        rc, out, _ = await self._exec(environment, "python3 -c " + shlex.quote(probe), 15)
        missing = set()
        if rc == 0 and out.strip():
            try:
                missing = set(json.loads(out.strip().splitlines()[-1]))
            except (json.JSONDecodeError, ValueError, TypeError):
                missing = set()
        if not missing:
            return
        packages = [pkg for pkg, module in CONTAINER_PREINSTALL_SPECS if module in missing]
        configured = self._agent_env("VNPT_WHEELHOUSE_DIR", "").strip()
        wheelhouse = pathlib.Path(configured) if configured else pathlib.Path(__file__).resolve().parents[1] / ".wheelcache" / "py312-linux"
        if not configured and not pathlib.Path(str(wheelhouse) + ".tar").is_file() and not wheelhouse.is_dir():
            wheelhouse = pathlib.Path("/opt/vnpt_wheels/py312-linux")
        tar_path = pathlib.Path(str(wheelhouse) + ".tar")
        temporary_tar = None
        try:
            if not tar_path.is_file() and wheelhouse.is_dir():
                wheels = list(wheelhouse.glob("*.whl"))
                if wheels:
                    fd, name = tempfile.mkstemp(prefix="vnpt-wheelhouse-", suffix=".tar")
                    os.close(fd)
                    temporary_tar = pathlib.Path(name)
                    with tarfile.open(temporary_tar, "w") as archive:
                        for wheel in wheels:
                            archive.add(wheel, arcname=wheel.name)
                    tar_path = temporary_tar
            if tar_path.is_file():
                await environment.upload_file(tar_path, "/tmp/_vnpt_wheels.tar")
                await self._exec(environment, "mkdir -p /tmp/_vnpt_wheels && tar -xf /tmp/_vnpt_wheels.tar -C /tmp/_vnpt_wheels", 30)
                cmd = "python3 -m pip install --root-user-action=ignore --quiet --disable-pip-version-check --no-index --find-links /tmp/_vnpt_wheels " + " ".join(shlex.quote(p) for p in packages)
                irc, _, _ = await self._exec(environment, cmd, 120)
                if irc != 0:
                    await self._exec(environment, cmd.replace("pip install ", "pip install --break-system-packages ", 1), 120)
                vrc, vout, _ = await self._exec(environment, "python3 -c " + shlex.quote(probe), 15)
                if vrc == 0 and vout.strip():
                    try:
                        missing = set(json.loads(vout.strip().splitlines()[-1]))
                    except (json.JSONDecodeError, ValueError, TypeError):
                        pass
            if missing and self._agent_env("VNPT_OFFLINE", "").strip().lower() not in ("1", "true", "yes"):
                still_pkgs = [pkg for pkg, module in CONTAINER_PREINSTALL_SPECS if module in missing]
                still = "python3 -m pip install --root-user-action=ignore --quiet --disable-pip-version-check --no-cache-dir " + " ".join(shlex.quote(p) for p in still_pkgs)
                orc, _, _ = await self._exec(environment, still, 120)
                if orc != 0 and orc != 124:
                    await self._exec(environment, still.replace("pip install ", "pip install --break-system-packages ", 1), 120)
        except (OSError, RuntimeError, asyncio.TimeoutError, tarfile.TarError):
            pass
        finally:
            await self._exec(environment, "rm -rf /tmp/_vnpt_wheels /tmp/_vnpt_wheels.tar", 15)
            if temporary_tar is not None:
                temporary_tar.unlink(missing_ok=True)

    async def _exec(self, env: BaseEnvironment, cmd: str, timeout_sec: int = 60) -> tuple[int, str, str]:
        t = max(5, min(int(timeout_sec), 180))
        try:
            result = await asyncio.wait_for(env.exec(cmd, cwd="/app", timeout_sec=t), timeout=t + 10)
            return result.return_code, result.stdout or "", result.stderr or ""
        except (asyncio.TimeoutError, TimeoutError, RuntimeError) as exc:
            return 124, "", f"Command timed out: {exc}" if isinstance(exc, (asyncio.TimeoutError, TimeoutError)) else str(exc)

    async def _upload_text(self, env: BaseEnvironment, remote_path: str, content: str, *, timeout_sec: float | int | None = 30.0, best_effort=False) -> bool:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", suffix=".tmp", delete=False) as local:
            local.write(content)
            local_path = pathlib.Path(local.name)
        try:
            async def _do():
                parent = str(pathlib.PurePosixPath(remote_path).parent)
                if parent not in ("", "."):
                    await self._exec(env, "mkdir -p " + shlex.quote(parent), 30)
                await env.upload_file(local_path, remote_path)
            if timeout_sec is None:
                await _do()
            else:
                await asyncio.wait_for(_do(), timeout=timeout_sec)
            return True
        except (asyncio.TimeoutError, TimeoutError, OSError, RuntimeError) as exc:
            if best_effort:
                print(f"[vnpt] upload skipped/timeout {remote_path}: {exc}", file=sys.stderr)
            else:
                raise
            return False
        finally:
            local_path.unlink(missing_ok=True)

    async def _read_bytes(self, env: BaseEnvironment, remote_path: str, *, timeout_sec: float | int = 30.0) -> bytes | None:
        with tempfile.NamedTemporaryFile(suffix=".bin", delete=False) as local:
            local_path = pathlib.Path(local.name)
        try:
            await asyncio.wait_for(env.download_file(remote_path, local_path), timeout=timeout_sec)
            return local_path.read_bytes()
        except (OSError, RuntimeError, asyncio.TimeoutError, TimeoutError):
            return None
        finally:
            local_path.unlink(missing_ok=True)

    async def _snapshot_hashes(self, env: BaseEnvironment, protected_dirs: tuple[str, ...] | None = None) -> dict[str, str]:
        from .tools import PROTECTED_DIRS
        roots = protected_dirs if protected_dirs is not None else PROTECTED_DIRS
        code = (
            "import hashlib,json,os\n"
            "roots=" + repr(roots) + "\n"
            "out={}\n"
            "for r in roots:\n"
            " if os.path.isdir(r):\n"
            "  for dp,_,fs in os.walk(r):\n"
            "   for f in fs:\n"
            "    p=os.path.join(dp,f)\n"
            "    try: out[p]=hashlib.sha256(open(p,'rb').read()).hexdigest()\n"
            "    except OSError: pass\n"
            "print(json.dumps(out))"
        )
        rc, out, _ = await self._exec(env, "python3 -c " + shlex.quote(code), 30)
        if rc == 0 and out.strip():
            try:
                return json.loads(out.strip().splitlines()[-1])
            except (json.JSONDecodeError, ValueError):
                return {}
        return {}

    async def _probe_env(self, env: BaseEnvironment) -> tuple[str, bool, str, str, list[str]]:
        code = (
            "import os,glob,json\n"
            "app=sorted(glob.glob('/app/*'))[:80]\n"
            "files=[]\n"
            "for root,dirs,names in os.walk('/app'):\n"
            " rel=os.path.relpath(root,'/app')\n"
            " depth=0 if rel=='.' else rel.count(os.sep)+1\n"
            " dirs[:]=[d for d in sorted(dirs) if not d.startswith('.') and d not in ('output','__pycache__','node_modules') and depth<3]\n"
            " for name in sorted(names):\n"
            "  if name.startswith('.'): continue\n"
            "  files.append(os.path.join(root,name))\n"
            "  if len(files)>=80: break\n"
            " if len(files)>=80: break\n"
            "print(json.dumps({'app':app,'files':files,'session':os.path.isfile('/app/.session'),"
            "'gui':os.path.isfile('/app/.gui_token'),'display':os.environ.get('DISPLAY',''),"
            "'x11_live':bool(glob.glob('/tmp/.X11-unix/X*'))}))"
        )
        rc, out, _ = await self._exec(env, "python3 -c " + shlex.quote(code), 30)
        probe = {}
        if rc == 0 and out.strip():
            try:
                probe = json.loads(out.strip().splitlines()[-1])
            except (json.JSONDecodeError, ValueError):
                probe = {}
        await self._upload_text(env, "/tmp/vnpt_kit.py", VNPT_KIT_PY)
        display = str(probe.get("display") or "").strip()
        x11_live = bool(probe.get("x11_live"))
        backend = "gui_api" if probe.get("gui") else ("x11" if (display and x11_live) else "")
        text = "probe " + json.dumps(probe, ensure_ascii=False)
        app_files = [str(path) for path in probe.get("files", [])]
        return text, bool(probe.get("session")), backend, (display or ":99"), app_files

    async def run(self, instruction: str, environment: BaseEnvironment, context: AgentContext) -> None:
        base_url = self.model_connection.resolved_base_url
        api_key = self.model_connection.api_key
        client = AsyncOpenAI(base_url=base_url, api_key=api_key, timeout=120.0, max_retries=0)
        models = llm.pick_models(self._agent_env("VNPTAI_MODELS", "") or None, self.model_connection.model_id)
        try:
            task_timeout_sec = max(120, int(self._agent_env("VNPT_TASK_TIMEOUT_SEC", str(llm.TASK_TIMEOUT_SEC))))
        except ValueError:
            task_timeout_sec = llm.TASK_TIMEOUT_SEC
        task_soft_budget_sec = max(60, task_timeout_sec - 60)
        try:
            pro_turn_cap = max(8, int(self._agent_env("VNPT_PRO_TURN_CAP", "42")))
        except ValueError:
            pro_turn_cap = 42
        logs_dir = self.logs_dir
        trajectory = TrajectoryWriter(logs_dir, self.name(), self.version(), models["swift"])
        trace_full = logs_dir / "trace_full.jsonl" if self._agent_env("VNPT_FULL_TRACE", "").strip().lower() in ("1", "true", "yes") else None
        if trace_full:
            trace_full.parent.mkdir(parents=True, exist_ok=True)

        probe_text, has_web, gui_backend, x11_display, app_files = await self._probe_env(environment)
        protected_dirs = extract_protected_dirs(instruction)
        initial_hashes = await self._snapshot_hashes(environment, protected_dirs)
        state = StateCard()
        gui_state = GuiState()

        async def exec_fn(cmd: str, timeout: int) -> tuple[int, str, str]:
            return await self._exec(environment, cmd, timeout)
        async def upload_text(path: str, text: str, *, timeout_sec=30.0, best_effort=False) -> bool:
            return await self._upload_text(environment, path, text, timeout_sec=timeout_sec, best_effort=best_effort)

        ctx = RunCtx(environment, client, models, exec_fn, upload_text,
                     lambda path: self._read_bytes(environment, path),
                     gui_backend, x11_display, state, gui_state,
                     initial_hashes, float(task_soft_budget_sec), has_web=has_web,
                     required_vn_labels=extract_required_vn_labels(instruction),
                     expected_outputs=extract_expected_outputs(instruction),
                     expected_json_keys=extract_expected_json_keys(instruction),
                     instruction=instruction,
                     protected_dirs=protected_dirs)
        skill_keys = select_skills(
            has_web=has_web,
            gui_backend=gui_backend,
            app_files=app_files,
            probe_text=probe_text,
            instruction=instruction,
        )
        injected_skills = set(skill_keys)
        state.loaded_skills = list(skill_keys)
        skill_block = render_skill_block(skill_keys, gui_backend=gui_backend)
        intro = instruction + "\n" + probe_text + ("\n\n" + skill_block if skill_block else "")
        messages: list[dict[str, Any]] = [
            {"role": "system", "content": build_system_prompt()},
            {"role": "user", "content": intro},
        ]
        history: list[str] = []
        history_dirty = False

        async def sync_history() -> None:
            nonlocal history_dirty
            if not history_dirty:
                return
            ok = await upload_text("/tmp/work/history.jsonl", "\n".join(history) + "\n", timeout_sec=15.0, best_effort=True)
            if ok:
                history_dirty = False
        trace_rows: list[dict[str, Any]] = []
        finished = False
        started = time.monotonic()
        recent_errors = 0
        after_ocr = False
        after_pin = False
        has_image = False
        pro_turns = 0
        swift_no_plan_streak = 0
        last_tool = ""
        last_summary_sig = ""
        verify_now = False
        after_length_trunc = False
        output_audit_turns = 0
        cooldown_until = llm.pacer.cooldown_until if self._agent_env("VNPT_SHARED_COOLDOWN", "0") == "1" else {}
        wrapup_warned = False
        mid_progress_warned = False
        response_id = None
        message = None
        prev_side: dict[str, list[int]] = {}
        consec_llm_fails = 0
        tool_progress = 0

        def _circuit_broken() -> bool:
            # Only break when BOTH pro and swift are daily-quota exhausted (>180s lock).
            now_m = time.monotonic()
            pro_cd = cooldown_until.get(models.get("pro", ""), 0.0)
            swift_cd = cooldown_until.get(models.get("swift", ""), 0.0)
            return bool(pro_cd > now_m + 180.0 and swift_cd > now_m + 180.0)

        def _record_step(msg: str) -> None:
            extra: dict[str, Any] = {
                "llm_sec": llm_sec,
                "tool_sec": time.monotonic() - tool_started,
                "effort": actual_effort,
                "reason": reason,
                "timed_out": timed_out,
                "cached_tokens": cached_tokens,
                "shift_cause_level": step_shift_cause_level,
            }
            if ctx.side_tokens:
                delta: dict[str, list[int]] = {}
                for k, v in ctx.side_tokens.items():
                    p = prev_side.get(k, [0, 0])
                    dp, dc = int(v[0]) - int(p[0]), int(v[1]) - int(p[1])
                    if dp or dc:
                        delta[k] = [dp, dc]
                if delta:
                    extra["side_tokens"] = delta
                prev_side.clear()
                for k, v in ctx.side_tokens.items():
                    prev_side[k] = [int(v[0]), int(v[1])]
            trajectory.add_step(source="agent", message=msg,
                                model_name=actual_model, response_id=response_id,
                                prompt_tokens=prompt_tokens,
                                completion_tokens=completion_tokens, tool_calls=tool_calls,
                                observations=observations,
                                extra=extra)
            if trace_full:
                row = {"step_id": len(trace_rows) + 1, "model_name": actual_model,
                       "prompt_tokens": prompt_tokens, "completion_tokens": completion_tokens,
                       "tool_calls": tool_calls, "observations_full": observations,
                       "extra": extra}
                if message is not None:
                    reasoning = getattr(message, "reasoning_content", None) or getattr(message, "reasoning", None)
                    if not reasoning:
                        model_extra = getattr(message, "model_extra", None)
                        if isinstance(model_extra, dict):
                            reasoning = model_extra.get("reasoning_content") or model_extra.get("reasoning")
                    if reasoning:
                        row["reasoning"] = reasoning
                    assistant_text = str(getattr(message, "content", "") or "").strip()
                    if assistant_text:
                        row["assistant_text"] = assistant_text
                trace_rows.append(row)
                trace_full.write_text("\n".join(json.dumps(item, ensure_ascii=False) for item in trace_rows) + "\n", encoding="utf-8")

        try:
            for step in range(1, llm.MAX_STEPS + 1):
                ctx.step = step
                elapsed = time.monotonic() - started
                ctx.remaining_sec = max(0.0, task_soft_budget_sec - elapsed)
                if ctx.remaining_sec <= 0:
                    break
                wrapup_now = bool(ctx.remaining_sec <= 90 or step >= llm.MAX_STEPS - 2)
                if wrapup_now and not wrapup_warned:
                    verify_now = True
                    wrapup_warned = True
                route_mode = "pro" if self._agent_env("VNPT_ROUTE_MODE", "balanced").strip() == "pro" else "balanced"
                effective_pro_cap = max(pro_turn_cap, pro_turns + 6) if ctx.flagged_finish_sig else pro_turn_cap
                route = llm.RouteState(step, route_mode,
                                       last_tool, has_image, recent_errors, pro_turns,
                                       effective_pro_cap, ctx.remaining_sec, after_ocr, after_pin, verify_now,
                                        cooldown_until=cooldown_until,
                                        repeated_action=ctx.repeated_action,
                                        exec_issue=ctx.last_exec_issue,
                                        has_gui=bool(gui_backend),
                                        after_length_trunc=after_length_trunc)
                ctx.last_exec_issue = ""
                verify_now = False
                after_length_trunc = False
                model, effort, reason = llm.choose_model(route, models)
                tool_schemas = build_tool_schemas(has_gui=bool(gui_backend))
                state.step = step
                state.remaining_sec = int(ctx.remaining_sec)
                state.has_web_or_gui = bool(has_web or gui_backend)
                state_card_text = state.render()
                budget = max(8000, 18000 - estimate_tokens([{"role": "user", "content": state_card_text}]))
                view_messages = [messages[0], messages[1]] + messages[2:]
                view_messages, cstats = compact_messages(view_messages, max_tokens=budget,
                                                         keep_recent_turns=6, tools=tool_schemas)
                state_card = {"role": "user", "content": state_card_text}
                view_messages.append(state_card)
                if not wrapup_now and not mid_progress_warned:
                    if gui_backend and ctx.remaining_sec <= 240 and state.writes_2xx == 0 and not state.output_files:
                        mid_progress_warned = True
                        view_messages.append({
                            "role": "user",
                            "content": (
                                f"[NHẮC TIẾN ĐỘ] step={step}/{llm.MAX_STEPS} | còn ~{int(ctx.remaining_sec)}s | "
                                f"writes_2xx=0 | gui_actions={state.gui_actions}. "
                                "Nếu đề bài có thao tác cập nhật/duyệt/từ chối trên web/UI, hãy chốt kế hoạch "
                                "và thực hiện ngay từng mục đã đủ dữ kiện thay vì chỉ tra cứu."
                            ),
                        })
                    elif has_web and not gui_backend and ctx.remaining_sec <= 220 and state.writes_2xx == 0 and not state.output_files:
                        mid_progress_warned = True
                        view_messages.append({
                            "role": "user",
                            "content": (
                                f"[NHẮC TIẾN ĐỘ] step={step}/{llm.MAX_STEPS} | còn ~{int(ctx.remaining_sec)}s | "
                                "writes_2xx=0 | output_files=0. "
                                "Dừng khảo sát lẻ từng trang/mục: gom các truy vấn còn lại vào 1 lệnh exec_python duy nhất, "
                                "chốt pin_fact(key='plan') và bắt đầu thực hiện các thao tác ghi/duyệt cùng tạo /app/output/* ngay."
                            ),
                        })
                    elif (not has_web) and (not gui_backend) and not state.output_files and (ctx.remaining_sec <= 200 or step >= 25):
                        mid_progress_warned = True
                        view_messages.append({
                            "role": "user",
                            "content": (
                                f"[NHẮC TIẾN ĐỘ] step={step}/{llm.MAX_STEPS} | còn ~{int(ctx.remaining_sec)}s | output_files=0. "
                                "Gom phần phân tích còn lại vào 1 lệnh exec_python gọn, tạo tệp /app/output/* và đọc lại xác minh sớm."
                            ),
                        })
                if wrapup_now:
                    outputs = ", ".join(state.output_files) if state.output_files else "(chưa có tệp nào)"
                    missing_expected = find_missing_outputs(ctx.expected_outputs, state.output_files)
                    missing_note = (
                        f" | THIẾU output bắt buộc: {', '.join(missing_expected)}"
                        if missing_expected else ""
                    )
                    prog_txt = state.pinned.get("progress", "")
                    plan_txt = prog_txt if (prog_txt and ("[ ]" in prog_txt or "[x]" in prog_txt.lower())) else state.pinned.get("plan", "")
                    has_unchecked = "[ ]" in plan_txt
                    needs_write = has_unchecked or bool(missing_expected) or (has_web and not gui_backend and state.writes_2xx == 0)
                    extra_urgent = (
                        "KHÔNG duyệt lặp màn hình cũ hay gọi thêm extract_vision lô lớn; chốt ngay quyết định từ dữ kiện đã có, "
                        "THỰC HIỆN NỐT các thao tác ghi/duyệt/từ chối còn `[ ]` và ghi /app/output/* NGAY LẬP TỨC rồi gọi finish."
                        if (not state.output_files or needs_write)
                        else "Đừng đọc lại tài liệu đã xem hay ghi đè output nếu không có lỗi rõ ràng; đối chiếu nhanh rồi gọi finish()."
                    )
                    view_messages.append({
                        "role": "user",
                        "content": (
                            f"[NHẮC KẾT THÚC] step={step}/{llm.MAX_STEPS} | còn ~{int(ctx.remaining_sec)}s | "
                            f"writes_2xx={state.writes_2xx} | gui_actions={state.gui_actions} | output_files={outputs}{missing_note}. "
                            "Nếu đề bài còn thao tác cập nhật/duyệt/từ chối trên UI/DB chưa thực hiện thì làm ngay "
                            "trước khi ghi output cuối; đối chiếu lại dữ liệu thật rồi gọi finish. "
                            + extra_urgent
                        ),
                    })
                dropped_preview = cstats.get("dropped_preview", "")
                summary_sig = hashlib.sha256(dropped_preview.encode("utf-8")).hexdigest() if dropped_preview else ""
                if (cstats.get("dropped_turns", 0) >= 2 and dropped_preview and summary_sig != last_summary_sig
                        and time.monotonic() >= ctx.flash_cooldown_until and ctx.remaining_sec >= 90 and models.get("flash")):
                    summary_text, s_pt, s_ct, saw_429 = await summarize_dropped_with_flash(
                        client,
                        models["flash"],
                        dropped_preview,
                        goal=instruction[:400],
                        state_summary=state.render()[:600],
                        timeout_sec=12.0,
                    )
                    last_summary_sig = summary_sig
                    if saw_429:
                        ctx.flash_cooldown_until = max(ctx.flash_cooldown_until, time.monotonic() + 60.0)
                    if summary_text:
                        view_messages.insert(2, {"role": "user", "content": "[TÓM TẮT NGỮ CẢNH CŨ — đối chiếu lịch sử/DB nếu nghi ngờ]\n" + summary_text})
                    if s_pt or s_ct:
                        flash_model = models.get("flash", "")
                        if flash_model:
                            slot = ctx.side_tokens.setdefault(flash_model, [0, 0])
                            slot[0] += int(s_pt)
                            slot[1] += int(s_ct)
                if (cstats["truncated_tool_outputs"] or cstats["dropped_messages"]) and history:
                    await sync_history()
                llm_started = time.monotonic()
                tool_started = llm_started
                actual_model = model
                actual_effort = effort
                llm_sec = 0.0
                timed_out = False
                prompt_tokens = 0
                completion_tokens = 0
                cached_tokens = 0
                step_shift_cause_level = 0
                tool_calls = []
                observations = []
                response_id = None
                message = None
                # Circuit-break: both pro and swift daily-quota exhausted (>180s).
                if _circuit_broken():
                    reason = "circuit-break: pro+swift daily quota exhausted"
                    _record_step(f"[ERROR] {reason}")
                    history.append(format_history_line(step, "tool", reason))
                    history_dirty = True
                    await sync_history()
                    break
                try:
                    swift_think = self._agent_env("VNPT_SWIFT_THINKING", "1") == "1"
                    if model == models.get("pro"):
                        max_out = 8192
                    elif last_tool == "exec_python" or (model == models.get("swift") and swift_think):
                        max_out = 8192
                    else:
                        max_out = 4096
                    response, actual_model, actual_effort, llm_sec, timed_out = await llm.call_llm(
                        client, model, view_messages, tool_schemas,
                        effort=effort, max_tokens=max_out,
                        remaining_sec=ctx.remaining_sec, fallback_model=models["swift"],
                        route_reason=reason,
                        cooldown_until=cooldown_until, alt_models=models,
                        allow_flash_on_failover=False,
                        hold_pro_on_429=bool(model == models.get("pro") and llm.should_hold_pro(route)),
                        hold_pro_cap=8.0 if (route.step == 1 or route.after_pin or route.verify_now or route.last_tool == "finish") else 5.0,
                        env_get=self._agent_env)
                    if actual_model != model:
                        reason = f"{reason} (runtime fallback -> {actual_model.split('/')[-1]})"
                except (APIError, APITimeoutError, RateLimitError, asyncio.TimeoutError, OSError) as exc:
                    consec_llm_fails += 1
                    llm_sec = time.monotonic() - llm_started
                    err_name = f"{type(exc).__name__}: {exc}"
                    err_low = err_name.lower()
                    exc_sc = getattr(exc, "status_code", None)
                    is_429_exc = isinstance(exc, RateLimitError) or exc_sc == 429
                    is_vk_expired = "virtual key expired" in err_low
                    is_transient_gw = is_429_exc or is_vk_expired or (exc_sc in (500, 502, 503, 504)) or isinstance(exc, (APITimeoutError, asyncio.TimeoutError, OSError)) or ("connection" in err_low)
                    if not is_transient_gw:
                        recent_errors += 1
                    history.append(format_history_line(step, "tool", err_name))
                    history_dirty = True
                    if is_429_exc:
                        if model == models.get("flash"):
                            ctx.flash_cooldown_until = max(ctx.flash_cooldown_until, time.monotonic() + 60.0)
                    # Record lightweight step so agent/ is never silently blank.
                    _record_step(f"[ERROR] {err_name}")
                    if _circuit_broken() or (not is_vk_expired and consec_llm_fails >= 6 and tool_progress == 0):
                        await sync_history()
                        break
                    if is_vk_expired and consec_llm_fails >= 24 and tool_progress == 0:
                        await sync_history()
                        break
                    # Avoid spin-loop on 429 or transient gateway errors (5xx/virtual key rotation/connection blips).
                    if ctx.remaining_sec <= 25.0:
                        await sync_history()
                        break
                    if isinstance(exc, RateLimitError) or getattr(exc, "status_code", None) == 429:
                        now_w = time.monotonic()
                        cands = [cooldown_until.get(m, 0.0) - now_w for m in (models.get("pro"), models.get("swift")) if m]
                        pos = [c for c in cands if c > 0.0]
                        cd_wait = min(pos) if pos else 5.0
                        sleep_s = min(max(cd_wait, 2.0), 15.0, max(0.0, ctx.remaining_sec - 20.0))
                    elif is_vk_expired:
                        sleep_s = min(5.0, max(0.0, ctx.remaining_sec - 20.0))
                    else:
                        sleep_s = min(3.0 * consec_llm_fails, 12.0, max(0.0, ctx.remaining_sec - 20.0))
                    if sleep_s > 0:
                        await asyncio.sleep(sleep_s)
                        ctx.remaining_sec = max(0.0, task_soft_budget_sec - (time.monotonic() - started))
                    continue
                consec_llm_fails = 0
                choices = getattr(response, "choices", None) or []
                if not choices:
                    recent_errors += 1
                    consec_llm_fails += 1
                    history.append(format_history_line(step, "tool", "LLM returned empty response/timeout"))
                    history_dirty = True
                    _record_step("[ERROR] LLM returned empty response/timeout")
                    if _circuit_broken() or (consec_llm_fails >= 5 and tool_progress == 0) or ctx.remaining_sec <= 25.0:
                        await sync_history()
                        break
                    continue
                message = choices[0].message
                response_id = getattr(response, "id", None)
                finish_reason = getattr(choices[0], "finish_reason", None)
                raw_calls_preview = getattr(message, "tool_calls", None) or []
                length_truncated_no_tool = finish_reason == "length" and not raw_calls_preview
                if length_truncated_no_tool:
                    after_length_trunc = True
                    verify_now = True
                    note = (
                        "[Cảnh báo] Phản hồi trước bị cắt do chạm max_tokens trước khi gọi tool (finish_reason=length). "
                        "KHÔNG liệt kê từng tệp/dòng trong suy luận; hãy gọi trực tiếp 1 lệnh exec_python gọn để kiểm tra, tính toán hoặc ghi /app/output/* ngay."
                    )
                    messages.append({"role": "user", "content": note})
                    history.append(format_history_line(step, "tool", note))
                    history_dirty = True
                usage = getattr(response, "usage", None)
                prompt_tokens = int(getattr(usage, "prompt_tokens", 0) or ctx.last_prompt_tokens)
                completion_tokens = int(getattr(usage, "completion_tokens", 0) or ctx.last_completion_tokens)
                cached_tokens = extract_cached_tokens(usage)
                ctx_pressure_notice = ctx.token_guard.record_prompt_usage(
                    prompt_tokens, cached_tokens=cached_tokens, model=actual_model,
                )
                step_shift_cause_level = 0
                raw_calls = getattr(message, "tool_calls", None) or []
                if not length_truncated_no_tool:
                    assistant = {"role": "assistant", "content": getattr(message, "content", None) or ""}
                    if raw_calls:
                        tool_progress += 1
                        assistant["tool_calls"] = [call.model_dump() if hasattr(call, "model_dump") else dict(call) for call in raw_calls]
                    messages.append(assistant)
                tool_calls = []
                observations = []
                pending_images: list[str] = []
                pending_skills: list[str] = []
                tool_started = time.monotonic()
                clean_step = True
                step_after_pin = False
                step_after_ocr = False
                step_has_image = False
                step_repeated = False
                step_output_changed = False
                if not raw_calls:
                    ctx.last_action_sig = ""
                ctx.current_model_role = llm._model_role(actual_model, models)
                ctx.step_ocr_paths_used = 0
                step_ocr_reads = 0
                for call in raw_calls:
                    ctx.remaining_sec = max(0.0, task_soft_budget_sec - (time.monotonic() - started))
                    fn = call.function.name if hasattr(call, "function") else call["function"]["name"]
                    raw_args = call.function.arguments if hasattr(call, "function") else call["function"]["arguments"]
                    try:
                        args = json.loads(raw_args) if isinstance(raw_args, str) else dict(raw_args)
                    except (json.JSONDecodeError, ValueError, TypeError) as exc:
                        args = {}
                        ctx.last_action_sig = ""
                        messages.append({"role": "tool", "tool_call_id": getattr(call, "id", fn), "content": f"JSON arguments không hợp lệ: {exc}"})
                        recent_errors += 1
                        continue
                    if fn == "read_file" and "/tmp/work/ocr" in str(args.get("path", "")):
                        step_ocr_reads += 1
                    prev_writes = state.writes_2xx
                    prev_gui_actions = state.gui_actions
                    prev_outputs_count = len(state.output_files)
                    prev_output_seq = ctx.output_write_seq
                    result = await dispatch_tool(fn, args, ctx)
                    if fn != "pin_fact":
                        step_repeated = step_repeated or ctx.repeated_action
                    tool_calls.append({"name": fn, "arguments": args})
                    shown_text = result.text
                    filtered_by_flash = False
                    history.append(format_history_line(step, "tool", result.text))
                    history_dirty = True
                    cmd_str = str(args.get("command") or args.get("code") or args.get("path") or "")
                    is_history_read = "history.jsonl" in cmd_str
                    trigger = len(result.text) > 20000 or (not result.ok and len(result.text) > 6000)
                    min_len = 6000 if not result.ok else 20000
                    filter_model = models.get("swift") or models.get("flash", "")
                    filter_cd = cooldown_until.get(filter_model, 0.0) if (models.get("swift") and filter_model == models.get("swift")) else ctx.flash_cooldown_until
                    if (fn in ("read_file", "run_bash", "exec_python") and not result.is_ocr
                            and not is_history_read
                            and trigger and time.monotonic() >= filter_cd
                            and ctx.remaining_sec >= 90 and filter_model):
                        await sync_history()
                        filtered, f_pt, f_ct, saw_429 = await filter_long_output_with_flash(
                            client, models.get("flash", ""), fn, result.text,
                            goal=instruction[:400], timeout_sec=15.0, min_len=min_len,
                            swift_model=models.get("swift", ""))
                        if saw_429:
                            if models.get("swift") and filter_model == models.get("swift"):
                                cooldown_until[filter_model] = max(cooldown_until.get(filter_model, 0.0), time.monotonic() + 60.0)
                            else:
                                ctx.flash_cooldown_until = max(ctx.flash_cooldown_until, time.monotonic() + 60.0)
                        if f_pt or f_ct:
                            slot = ctx.side_tokens.setdefault(filter_model, [0, 0])
                            slot[0] += int(f_pt)
                            slot[1] += int(f_ct)
                        if filtered:
                            if not result.ok:
                                shown_text = (
                                    f"[{filter_model} chẩn đoán lỗi từ {len(result.text)} ký tự]\n{filtered}\n\n"
                                    f"[Nguyên văn đầu/cuối — lưu response HTML/API lớn ra /tmp/*.html|json rồi parse bằng Python; khi xem /tmp/work/history.jsonl chỉ in đúng step và snippet ngắn, KHÔNG in raw line]\n"
                                    f"{result.text[:2000]}\n...\n{result.text[-1500:]}"
                                )
                            else:
                                shown_text = f"{filtered}\n[{filter_model} lọc từ {len(result.text)} ký tự gốc; lưu response HTML/API lớn ra /tmp/*.html|json rồi parse bằng Python. Khi xem /tmp/work/history.jsonl chỉ in đúng step và snippet ngắn (KHÔNG in raw line)]"
                            filtered_by_flash = True
                        else:
                            shown_text += f"\n[{filter_model} không lọc được đầu ra; đang dùng nguyên văn kết quả tool.]"
                    if not result.is_ocr and (len(shown_text) > 24000 or (is_history_read and len(shown_text) > 20000)):
                        await sync_history()
                        shown_text = shown_text[:10000] + f"\n\n[đã rút gọn giữa từ {len(shown_text)} ký tự để tránh tràn ngữ cảnh; lưu response HTML/API lớn ra /tmp/*.html|json và parse bằng Python; khi xem /tmp/work/history.jsonl chỉ in đúng step và snippet ngắn, KHÔNG in raw line]\n\n" + shown_text[-6000:]
                    output_changed = (
                        ctx.output_write_seq > prev_output_seq
                        or len(state.output_files) > prev_outputs_count
                    )
                    step_output_changed = step_output_changed or output_changed
                    if (
                        actual_model != models.get("pro")
                        and result.ok
                        and output_changed
                        and fn in ("exec_python", "write_file", "edit_file", "run_bash")
                    ):
                        verify_now = True
                        output_audit_turns = 1
                        shown_text += (
                            "\n[Kiểm chứng đầu ra: tệp /app/output/* vừa được ghi bởi v-swift — "
                            "lượt tiếp theo hãy đối chiếu kỹ từng mục, ánh xạ quy tắc, thứ tự sắp xếp, thao tác ghi DB/UI và số liệu với dữ liệu gốc trước khi finish()]"
                        )
                    made_progress = (
                        state.writes_2xx > prev_writes
                        or output_changed
                        or (
                            fn == "gui_act"
                            and result.ok
                            and getattr(gui_state, "stuck", 0) == 0
                            and getattr(gui_state, "revisit_streak", 0) < 3
                            and state.gui_actions > prev_gui_actions
                        )
                    )
                    if made_progress:
                        ctx.fix_loop.reset_epoch()
                    elif (not result.ok) or (
                        fn == "gui_act"
                        and (getattr(gui_state, "stuck", 0) >= 2 or getattr(gui_state, "revisit_streak", 0) >= 4)
                    ):
                        sig = ctx.fix_loop.record_failure(
                            fn,
                            result.text,
                            target=_action_target(fn, args),
                            is_read_only=(fn in ("read_file", "view_image", "pin_fact")),
                        )
                        if sig is not None:
                            step_shift_cause_level = max(step_shift_cause_level, sig.level)
                            ctx.shift_cause_level = max(ctx.shift_cause_level, sig.level)
                            shown_text += "\n" + sig.directive
                            if sig.level >= 3 and not ctx.last_exec_issue:
                                ctx.last_exec_issue = f"shift_cause_l{sig.level}"
                    observations.append({
                        "tool": fn,
                        "ok": result.ok,
                        "text": result.text[:8000],
                        "raw_len": len(result.text),
                        "shown_len": len(shown_text),
                        "filtered_by_flash": filtered_by_flash,
                    })
                    messages.append({"role": "tool", "tool_call_id": getattr(call, "id", fn), "content": shown_text})
                    if fn == "finish" and not result.done:
                        clean_pass = (
                            "| critic=PASS:pro" in result.text
                            and "[CẢNH BÁO ĐỊNH DẠNG" not in result.text
                            and "unchecked_plan=" not in result.text
                            and "[CHẶN FINISH" not in result.text
                        )
                        if not clean_pass:
                            verify_now = True
                    elif fn != "gui_act" and prev_writes == 0 and state.writes_2xx > 0:
                        verify_now = True
                    new_skills = detect_runtime_skills(result.text, injected_skills)
                    if new_skills:
                        pending_skills.extend(new_skills)
                        injected_skills.update(new_skills)
                        state.loaded_skills = [key for key in SKILL_KEYS if key in injected_skills]
                    if result.image_url:
                        pending_images.append(result.image_url)
                    last_tool = fn
                    step_after_ocr = step_after_ocr or result.is_ocr
                    step_after_pin = step_after_pin or result.is_pin
                    step_has_image = step_has_image or result.is_image or bool(result.image_url) or (fn == "gui_act" and getattr(gui_state, "stuck", 0) >= 1)
                    escalated = False
                    if fn == "gui_act" and getattr(gui_state, "stuck", 0) >= 2:
                        recent_errors += 1
                        clean_step = False
                        escalated = True
                    if fn == "extract_vision" and ("[OCR ERROR 429]" in result.text or any(
                            (part.split("]", 1)[0].split(",", 1)[0].strip().split() or [""])[0] not in ("", "0")
                            for part in result.text.split("err_429=")[1:])):
                        recent_errors += 1
                        clean_step = False
                        escalated = True
                    if not result.ok:
                        recent_errors += 1
                        clean_step = False
                    if actual_model == models["pro"] and result.ok and not escalated and getattr(gui_state, "stuck", 0) < 2:
                        recent_errors = 0
                    if result.done:
                        finished = True
                        _record_step(str(getattr(message, "content", "") or "finished"))
                        await sync_history()
                        return
                if raw_calls and clean_step and getattr(gui_state, "stuck", 0) < 2:
                    recent_errors = 0
                ctx.repeated_action = step_repeated
                after_ocr = step_after_ocr
                after_pin = step_after_pin
                has_image = step_has_image
                if pending_skills:
                    messages.append({"role": "user", "content": render_skill_block(pending_skills, gui_backend=gui_backend)})
                if ctx_pressure_notice:
                    messages.append({"role": "user", "content": ctx_pressure_notice})
                for img_url in pending_images:
                    messages.append({"role": "user", "content": [
                        {"type": "text", "text": "Ảnh màn hình / hình ảnh vừa chụp từ tool:"},
                        {"type": "image_url", "image_url": {"url": img_url}},
                    ]})
                if actual_model == models.get("pro"):
                    pro_turns += 1
                    swift_no_plan_streak = 0
                    if step_output_changed or last_tool == "finish":
                        output_audit_turns = 0
                    elif output_audit_turns > 0 and not length_truncated_no_tool:
                        output_audit_turns -= 1
                        if output_audit_turns > 0:
                            verify_now = True
                else:
                    clean_step = bool(clean_step)
                    if ctx.plan_author_role == "pro" or state.output_files:
                        swift_no_plan_streak = 0
                    elif len(state.ocr_files) >= 12:
                        swift_no_plan_streak += 1
                        if swift_no_plan_streak >= 2:
                            verify_now = True
                            swift_no_plan_streak = 0
                if step_ocr_reads >= 4:
                    if not ctx.last_exec_issue:
                        ctx.last_exec_issue = "ocr_read_spam"
                    messages.append({
                        "role": "user",
                        "content": (
                            "[Hiệu năng] Không gọi read_file lẻ nhiều tệp /tmp/work/ocr/*.txt — "
                            "hãy dùng 1 lệnh exec_python duyệt /tmp/work/ocr/index.json để đọc/lọc toàn bộ kết quả OCR trong 1 lượt."
                        ),
                    })
                _record_step(str(getattr(message, "content", "") or ""))
                ctx.last_prompt_tokens = prompt_tokens
                ctx.last_completion_tokens = completion_tokens
                if not raw_calls and not length_truncated_no_tool:
                    messages.append({"role": "user", "content": "Hãy tiếp tục bằng một tool cụ thể hoặc finish khi đã xác minh."})
        finally:
            if not finished:
                history.append(format_history_line( llm.MAX_STEPS, "assistant",
                                                   "Tóm tắt cuối: dừng do hết soft budget hoặc đạt giới hạn bước."))
                history_dirty = True
            await sync_history()
            await client.close()
