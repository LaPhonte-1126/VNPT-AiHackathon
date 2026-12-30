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
    filter_long_output_with_flash,
    format_history_line,
    summarize_dropped_with_flash,
)
from .gui import GuiState
from .kit_py import VNPT_KIT_PY
from .skills import SKILL_KEYS, detect_runtime_skills, render_skill_block, select_skills
from .tools import (
    RunCtx,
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
        return "5.0.0"

    async def setup(self, environment: BaseEnvironment) -> None:
        if os.environ.get("VNPT_SKIP_PREINSTALL", "").lower() in ("1", "true", "yes"):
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
        configured = os.environ.get("VNPT_WHEELHOUSE_DIR", "").strip()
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
            if missing and os.environ.get("VNPT_OFFLINE", "").lower() not in ("1", "true", "yes"):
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
        try:
            result = await env.exec(cmd, cwd="/app", timeout_sec=max(5, min(int(timeout_sec), 180)))
            return result.return_code, result.stdout or "", result.stderr or ""
        except (asyncio.TimeoutError, TimeoutError, RuntimeError) as exc:
            return 124, "", f"Command timed out: {exc}" if isinstance(exc, (asyncio.TimeoutError, TimeoutError)) else str(exc)

    async def _upload_text(self, env: BaseEnvironment, remote_path: str, content: str, *, timeout_sec=None, best_effort=False) -> bool:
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

    async def _read_bytes(self, env: BaseEnvironment, remote_path: str) -> bytes | None:
        with tempfile.NamedTemporaryFile(suffix=".bin", delete=False) as local:
            local_path = pathlib.Path(local.name)
        try:
            await env.download_file(remote_path, local_path)
            return local_path.read_bytes()
        except (OSError, RuntimeError, asyncio.TimeoutError):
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
        models = llm.pick_models(os.environ.get("VNPTAI_MODELS"), self.model_connection.model_id)
        logs_dir = self.logs_dir
        trajectory = TrajectoryWriter(logs_dir, self.name(), self.version(), models["swift"])
        trace_full = logs_dir / "trace_full.jsonl" if os.environ.get("VNPT_FULL_TRACE", "").lower() in ("1", "true", "yes") else None
        if trace_full:
            trace_full.parent.mkdir(parents=True, exist_ok=True)

        probe_text, has_web, gui_backend, x11_display, app_files = await self._probe_env(environment)
        protected_dirs = extract_protected_dirs(instruction)
        initial_hashes = await self._snapshot_hashes(environment, protected_dirs)
        state = StateCard()
        gui_state = GuiState()

        async def exec_fn(cmd: str, timeout: int) -> tuple[int, str, str]:
            return await self._exec(environment, cmd, timeout)
        async def upload_text(path: str, text: str, *, timeout_sec=None, best_effort=False) -> bool:
            return await self._upload_text(environment, path, text, timeout_sec=timeout_sec, best_effort=best_effort)

        ctx = RunCtx(environment, client, models, exec_fn, upload_text,
                     lambda path: self._read_bytes(environment, path),
                     gui_backend, x11_display, state, gui_state,
                     initial_hashes, float(llm.TASK_SOFT_BUDGET_SEC), has_web=has_web,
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
        last_tool = ""
        last_summary_sig = ""
        last_summary_text = ""
        verify_now = False
        cooldown_until = llm.pacer.cooldown_until
        wrapup_warned = False

        def _record_step(msg: str) -> None:
            trajectory.add_step(source="agent", message=msg,
                                model_name=actual_model, prompt_tokens=prompt_tokens,
                                completion_tokens=completion_tokens, tool_calls=tool_calls,
                                observations=observations,
                                extra={"llm_sec": llm_sec, "tool_sec": time.monotonic() - tool_started,
                                       "effort": actual_effort, "reason": reason, "timed_out": timed_out})
            if trace_full:
                trace_rows.append({"step_id": len(trace_rows) + 1, "model_name": actual_model,
                                   "prompt_tokens": prompt_tokens, "completion_tokens": completion_tokens,
                                   "tool_calls": tool_calls, "observations_full": observations,
                                   "extra": {"llm_sec": llm_sec, "tool_sec": time.monotonic() - tool_started,
                                             "effort": actual_effort, "reason": reason, "timed_out": timed_out}})
                trace_full.write_text("\n".join(json.dumps(item, ensure_ascii=False) for item in trace_rows) + "\n", encoding="utf-8")

        try:
            for step in range(1, llm.MAX_STEPS + 1):
                ctx.step = step
                elapsed = time.monotonic() - started
                ctx.remaining_sec = max(0.0, llm.TASK_SOFT_BUDGET_SEC - elapsed)
                if ctx.remaining_sec <= 0:
                    break
                wrapup_now = bool(ctx.remaining_sec <= 75 or step >= llm.MAX_STEPS - 2)
                if wrapup_now and not wrapup_warned:
                    verify_now = True
                    wrapup_warned = True
                route = llm.RouteState(step, "pro" if os.environ.get("VNPT_ROUTE_MODE") == "pro" else "balanced",
                                       last_tool, has_image, recent_errors, pro_turns,
                                       24, ctx.remaining_sec, after_ocr, after_pin, verify_now,
                                        cooldown_until=cooldown_until,
                                        repeated_action=ctx.repeated_action,
                                        exec_issue=ctx.last_exec_issue,
                                        has_gui=bool(gui_backend))
                ctx.last_exec_issue = ""
                verify_now = False
                model, effort, reason = llm.choose_model(route, models)
                tool_schemas = build_tool_schemas(has_gui=bool(gui_backend))
                view_messages = [messages[0], messages[1]] + messages[2:]
                view_messages, cstats = compact_messages(view_messages, max_tokens=18000,
                                                         keep_recent_turns=6, tools=tool_schemas)
                state.step = step
                state.remaining_sec = int(ctx.remaining_sec)
                state.has_web_or_gui = bool(has_web or gui_backend)
                state_card = {"role": "user", "content": state.render()}
                view_messages.append(state_card)
                if wrapup_now:
                    outputs = ", ".join(state.output_files) if state.output_files else "(chưa có tệp nào)"
                    missing_expected = find_missing_outputs(ctx.expected_outputs, state.output_files)
                    missing_note = (
                        f" | chưa thấy output bắt buộc trong state: {', '.join(missing_expected)} (nếu chưa tạo thì ghi ngay)"
                        if missing_expected else ""
                    )
                    wrapup_tail = (
                        "Đã có output/ghi nhận — KHÔNG gọi thêm read_file/run_bash kiểm tra lặp lại, gọi finish() ngay."
                        if (not missing_expected and (state.output_files or state.writes_2xx > 0 or state.gui_actions > 0))
                        else "Đừng đọc lại tài liệu đã xem nếu không cần."
                    )
                    view_messages.append({
                        "role": "user",
                        "content": (
                            f"[NHẮC KẾT THÚC] step={step}/{llm.MAX_STEPS} | còn ~{int(ctx.remaining_sec)}s | "
                            f"writes_2xx={state.writes_2xx} | gui_actions={state.gui_actions} | output_files={outputs}{missing_note}. "
                            "Nếu còn output bắt buộc thì ghi ngay; đối chiếu lại với dữ liệu thật rồi gọi finish. "
                            + wrapup_tail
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
                        last_summary_text = summary_text
                        ctx.last_prompt_tokens += s_pt
                        ctx.last_completion_tokens += s_ct
                if cstats.get("dropped_turns", 0) >= 2 and last_summary_text:
                    view_messages.insert(2, {
                        "role": "user",
                        "content": "[TÓM TẮT NGỮ CẢNH CŨ — đối chiếu lịch sử/DB nếu nghi ngờ]\n" + last_summary_text,
                    })
                if (cstats["truncated_tool_outputs"] or cstats["dropped_messages"]) and history:
                    await sync_history()
                llm_started = time.monotonic()
                try:
                    swift_think = os.environ.get("VNPT_SWIFT_THINKING", "1") == "1"
                    max_out = 8192 if (model == models.get("pro") or last_tool == "exec_python" or (model == models.get("swift") and swift_think)) else 4096
                    is_critical = llm.is_critical_route(route)
                    response, actual_model, actual_effort, llm_sec, timed_out = await llm.call_llm(
                        client, model, view_messages, tool_schemas,
                        effort=effort, max_tokens=max_out,
                        remaining_sec=ctx.remaining_sec, fallback_model=models["swift"],
                        route_reason=reason,
                        cooldown_until=cooldown_until, alt_models=models,
                        allow_flash_on_failover=False,
                        hold_pro_on_429=bool(model == models.get("pro") and llm.should_hold_pro(route)),
                        hold_pro_cap=6.0)
                    if actual_model != model:
                        reason = f"{reason} (runtime fallback -> {actual_model.split('/')[-1]})"
                except (APIError, APITimeoutError, RateLimitError, asyncio.TimeoutError, OSError) as exc:
                    recent_errors += 1
                    history.append(format_history_line(step, "tool", f"{type(exc).__name__}: {exc}"))
                    history_dirty = True
                    if isinstance(exc, RateLimitError) or getattr(exc, "status_code", None) == 429:
                        if model == models.get("flash"):
                            ctx.flash_cooldown_until = max(ctx.flash_cooldown_until, time.monotonic() + 60.0)
                    continue
                choices = getattr(response, "choices", None) or []
                if not choices:
                    recent_errors += 1
                    history.append(format_history_line(step, "tool", "LLM returned empty response/timeout"))
                    history_dirty = True
                    continue
                message = choices[0].message
                usage = getattr(response, "usage", None)
                prompt_tokens = int(getattr(usage, "prompt_tokens", 0) or ctx.last_prompt_tokens)
                completion_tokens = int(getattr(usage, "completion_tokens", 0) or ctx.last_completion_tokens)
                assistant = {"role": "assistant", "content": getattr(message, "content", None) or ""}
                raw_calls = getattr(message, "tool_calls", None) or []
                if raw_calls:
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
                if not raw_calls:
                    ctx.last_action_sig = ""
                    recent_errors += 1
                for call in raw_calls:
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
                    prev_writes = state.writes_2xx
                    result = await dispatch_tool(fn, args, ctx)
                    if fn != "pin_fact":
                        step_repeated = step_repeated or ctx.repeated_action
                    tool_calls.append({"name": fn, "arguments": args})
                    shown_text = result.text
                    filtered_by_flash = False
                    history.append(format_history_line(step, "tool", result.text))
                    history_dirty = True
                    trigger = len(result.text) > 20000 or (not result.ok and len(result.text) > 4000)
                    min_len = 4000 if not result.ok else 20000
                    reading_history = "history.jsonl" in str(args.get("path", "") or args.get("code", "") or args.get("command", ""))
                    filter_model = models.get("swift") or models.get("flash") or ""
                    filter_ready = (
                        bool(filter_model)
                        and (llm.pacer.cooldown_left(filter_model) <= 0.0 if filter_model == models.get("swift") else time.monotonic() >= ctx.flash_cooldown_until)
                    )
                    if (fn in ("read_file", "run_bash", "exec_python") and not result.is_ocr
                            and not reading_history and trigger and filter_ready
                            and ctx.remaining_sec >= 90):
                        await sync_history()
                        filtered, f_pt, f_ct, saw_429 = await filter_long_output_with_flash(
                            client, filter_model, fn, result.text, goal=instruction[:400], timeout_sec=15.0, min_len=min_len)
                        if saw_429:
                            if filter_model == models.get("flash"):
                                ctx.flash_cooldown_until = max(ctx.flash_cooldown_until, time.monotonic() + 60.0)
                            else:
                                llm.pacer.mark_429(filter_model, 10.0, match_pending=False)
                        filter_label = filter_model.split("/")[-1]
                        if filtered:
                            if not result.ok:
                                shown_text = (
                                    f"[{filter_label} chẩn đoán lỗi từ {len(result.text)} ký tự]\n{filtered}\n\n"
                                    f"[Nguyên văn đầu/cuối — đầy đủ tại /tmp/work/history.jsonl]\n"
                                    f"{result.text[:2000]}\n...\n{result.text[-1500:]}"
                                )
                            else:
                                shown_text = f"{filtered}\n[{filter_label} lọc từ {len(result.text)} ký tự gốc; bản đầy đủ là JSONL từng dòng tại /tmp/work/history.jsonl (đọc từng dòng, KHÔNG json.load(open(...)))]"
                            ctx.last_prompt_tokens += f_pt
                            ctx.last_completion_tokens += f_ct
                            filtered_by_flash = True
                        else:
                            shown_text += f"\n[{filter_label} không lọc được đầu ra; đang dùng nguyên văn kết quả tool.]"
                    if not result.is_ocr and len(shown_text) > 24000:
                        await sync_history()
                        shown_text = shown_text[:10000] + f"\n\n[đã rút gọn giữa từ {len(shown_text)} ký tự để tránh tràn ngữ cảnh; bản đầy đủ tại /tmp/work/history.jsonl (JSONL từng dòng)]\n\n" + shown_text[-6000:]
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
                            "| critic=PASS:" in result.text
                            and "[CẢNH BÁO ĐỊNH DẠNG" not in result.text
                            and "unchecked_plan=" not in result.text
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
                for img_url in pending_images:
                    messages.append({"role": "user", "content": [
                        {"type": "text", "text": "Ảnh màn hình / hình ảnh vừa chụp từ tool:"},
                        {"type": "image_url", "image_url": {"url": img_url}},
                    ]})
                if actual_model == models.get("pro"):
                    pro_turns += 1
                else:
                    clean_step = bool(clean_step)
                _record_step(str(getattr(message, "content", "") or ""))
                ctx.last_prompt_tokens = prompt_tokens
                ctx.last_completion_tokens = completion_tokens
                if not raw_calls:
                    messages.append({"role": "user", "content": "Hãy tiếp tục bằng một tool cụ thể hoặc finish khi đã xác minh."})
        finally:
            if not finished:
                history.append(format_history_line( llm.MAX_STEPS, "assistant",
                                                   "Tóm tắt cuối: dừng do hết soft budget hoặc đạt giới hạn bước."))
                history_dirty = True
            await sync_history()
            await client.close()
