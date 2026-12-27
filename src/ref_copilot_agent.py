"""Independent local reference agent using GitHub Copilot CLI (`--model auto`).

STRICTLY for local reference trajectories & grading diagnostics inside `kit/jobs_ref/`.
NEVER pack or submit outputs from this agent to the VNPT Track 2 portal.

Key design choices (max capability, zero harness handicap):
- Uses a clean per-trial `COPILOT_HOME` (copying only `config.json` / auth files, NO `hooks/`)
  and strips all `ORCA_*` env vars so user hooks cannot cause 300-400s stalls.
- Streams JSONL events live in 65536B chunks to `agent/copilot_trace.jsonl`
  (no `proc.communicate()` RAM buffering and no 64KB `LimitOverrunError`).
- Kills the full process tree (`taskkill /F /T /PID`) on timeout or cancellation.
- Gives the agent a full upfront container dossier, file inventory, optional pre-staged
  PNG/GUI screenshots (`--attachment`), and unrestricted autonomy in a scratch `work_dir`.
"""
from __future__ import annotations

import asyncio
import datetime as dt
import json
import os
import pathlib
import shlex
import shutil
import subprocess
import tempfile
import time
from typing import Any

from harbor.agents.base import BaseAgent
from harbor.environments.base import BaseEnvironment
from harbor.models.agent.context import AgentContext


_PROBE_CMD = r"""
echo "===OUTPUT==="
ls -la /app/output 2>/dev/null || true
echo "===FILES==="
find /app/files /app/du_lieu_cu /app/backup -maxdepth 4 -type f -printf "%s\t%p\n" 2>/dev/null | sort -k2 | head -n 160 || true
echo "===APP_ROOT==="
ls -la /app 2>/dev/null || true
echo "===HOSTS_ENV==="
cat /etc/hosts 2>/dev/null | grep -vE '^\s*#|localhost|ip6-' || true
env | grep -E '^(DISPLAY|.*URL.*|.*HOST.*|.*PORT.*)=' || true
echo "===SESSIONS==="
if [ -f /app/.session ]; then echo "HAS_SESSION: $(cat /app/.session | head -c 200)"; fi
if [ -f /app/.gui_token ]; then echo "HAS_GUI_TOKEN: yes"; fi
echo "===TOOLS==="
for b in python3 curl pdftotext pdftoppm pdfinfo tesseract libreoffice xdotool import convert jq unzip; do
  command -v "$b" >/dev/null 2>&1 && echo -n "$b "
done
echo ""
python3 - <<'PY' 2>/dev/null || true
import importlib.util
pkgs = ["requests", "bs4", "lxml", "openpyxl", "pandas", "numpy", "PIL", "pypdf", "PyPDF2", "fitz", "pdfplumber", "docx", "playwright"]
avail = [p for p in pkgs if importlib.util.find_spec(p)]
print("PY_PKGS:", " ".join(avail) or "(stdlib only)")
PY
"""

_AUTH_CONFIG_FILES = (
    "config.json",
    "auth.json",
    "hosts.json",
    "apps.json",
    "oauth.json",
    "credentials.json",
)


def _kill_process_tree(pid: int) -> None:
    if os.name == "nt":
        subprocess.run(
            ["taskkill", "/F", "/T", "/PID", str(pid)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
    else:
        try:
            os.kill(pid, 9)
        except OSError:
            pass


def _prepare_clean_copilot_home(base_dir: pathlib.Path, tag: str) -> pathlib.Path:
    """Create a per-trial writable COPILOT_HOME with config/auth files only (NO hooks/)."""
    clean_home = base_dir / "_copilot_homes" / tag
    clean_home.mkdir(parents=True, exist_ok=True)
    src_root = pathlib.Path.home() / ".copilot"
    if src_root.is_dir():
        for fname in _AUTH_CONFIG_FILES:
            src_file = src_root / fname
            if src_file.is_file():
                shutil.copy2(src_file, clean_home / fname)
    return clean_home


def _build_copilot_cmd(
    copilot_bin: str,
    *,
    work_dir: pathlib.Path,
    model: str,
    max_cont: str,
    usage_path: pathlib.Path,
    images: list[pathlib.Path],
) -> list[str]:
    args: list[str] = [
        "--model",
        model,
        "--autopilot",
        "--max-autopilot-continues",
        max_cont,
        "--allow-all",
        "--no-ask-user",
        "--disable-builtin-mcps",
        "--no-custom-instructions",
        "--no-auto-update",
        "--no-color",
        "--output-format",
        "json",
        "--silent",
        "-C",
        str(work_dir),
        "--usage-output-file",
        str(usage_path),
    ]
    for img in images:
        args += ["--attachment", str(img)]
    if copilot_bin.lower().endswith(".ps1"):
        quoted = " ".join("'" + a.replace("'", "''") + "'" for a in args)
        return [
            "powershell.exe",
            "-NoProfile",
            "-NonInteractive",
            "-Command",
            f"& '{copilot_bin}' {quoted}",
        ]
    return [copilot_bin, *args]


def _extract_usage_metrics(usage_path: pathlib.Path) -> tuple[int, int, str]:
    """Read token totals and primary model from Copilot's --usage-output-file JSON."""
    if not usage_path.is_file():
        return 0, 0, ""
    try:
        data = json.loads(usage_path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, ValueError):
        return 0, 0, ""
    if not isinstance(data, dict):
        return 0, 0, ""

    total_in = 0
    total_out = 0
    models_seen: list[str] = []

    def _walk(node: Any) -> None:
        nonlocal total_in, total_out
        if isinstance(node, dict):
            has_tok = any(
                k in node
                for k in ("inputTokens", "input_tokens", "promptTokens", "prompt_tokens", "outputTokens", "output_tokens")
            )
            if has_tok:
                total_in += int(
                    node.get("inputTokens")
                    or node.get("input_tokens")
                    or node.get("promptTokens")
                    or node.get("prompt_tokens")
                    or 0
                )
                total_in += int(node.get("cacheReadTokens") or node.get("cachedInputTokens") or node.get("cache_read_tokens") or 0)
                total_out += int(
                    node.get("outputTokens")
                    or node.get("output_tokens")
                    or node.get("completionTokens")
                    or node.get("completion_tokens")
                    or 0
                )
                m = node.get("model") or node.get("modelId")
                if isinstance(m, str) and m.strip() and m.strip() not in models_seen:
                    models_seen.append(m.strip())
                return
            for k, v in node.items():
                if k in ("models", "byModel", "modelMetrics") and isinstance(v, dict):
                    for mk, mv in v.items():
                        if isinstance(mk, str) and mk.strip() and mk.strip() not in models_seen:
                            models_seen.append(mk.strip())
                        _walk(mv)
                else:
                    _walk(v)
        elif isinstance(node, list):
            for item in node:
                _walk(item)

    _walk(data)
    return total_in, total_out, (models_seen[0] if models_seen else "")


class RefCopilotAgent(BaseAgent):
    """Runs GitHub Copilot CLI (`--model auto`) on host with full capability against Harbor Docker."""

    @staticmethod
    def name() -> str:
        return "ref-copilot"

    def version(self) -> str:
        return "2.0.0"

    async def setup(self, environment: BaseEnvironment) -> None:
        pass

    async def _find_container_id(self, env: BaseEnvironment) -> str:
        res = await env.exec("hostname", cwd="/app", timeout_sec=15)
        lines = [ln.strip() for ln in (res.stdout or "").splitlines() if ln.strip()]
        if lines:
            return lines[-1]
        raise RuntimeError("Could not determine container hostname for docker exec")

    async def _stage_initial_images(
        self, cid: str, env: BaseEnvironment, work_dir: pathlib.Path, probe_text: str
    ) -> list[pathlib.Path]:
        """Pre-stage initial GUI screenshot or up to 3 small input images so Copilot sees them immediately."""
        img_dir = work_dir / "images"
        img_dir.mkdir(parents=True, exist_ok=True)
        staged: list[pathlib.Path] = []

        if "HAS_GUI_TOKEN: yes" in probe_text:
            res = await env.exec(
                "python3 -c \"import urllib.request; t=open('/app/.gui_token').read().strip(); "
                "r=urllib.request.urlopen(urllib.request.Request('http://gui.local:8000/v1/screenshot', headers={'Authorization':'Bearer '+t}), timeout=10); "
                "open('/tmp/_init_gui.png','wb').write(r.read()); print('OK')\"",
                cwd="/app",
                timeout_sec=15,
            )
            if "OK" in (res.stdout or ""):
                dst = img_dir / "init_gui.png"
                p = subprocess.run(
                    ["docker", "cp", f"{cid}:/tmp/_init_gui.png", str(dst)],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=15,
                    check=False,
                )
                if p.returncode == 0 and dst.is_file() and dst.stat().st_size > 0:
                    staged.append(dst)

        if not staged and "DISPLAY=" in probe_text:
            disp = ":99"
            for ln in probe_text.splitlines():
                if ln.startswith("DISPLAY="):
                    disp = ln.split("=", 1)[1].strip() or ":99"
                    break
            res = await env.exec(
                f"DISPLAY={shlex.quote(disp)} import -window root /tmp/_init_x11.png 2>/dev/null && echo OK || true",
                cwd="/app",
                timeout_sec=15,
            )
            if "OK" in (res.stdout or ""):
                dst = img_dir / "init_x11.png"
                p = subprocess.run(
                    ["docker", "cp", f"{cid}:/tmp/_init_x11.png", str(dst)],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=15,
                    check=False,
                )
                if p.returncode == 0 and dst.is_file() and dst.stat().st_size > 0:
                    staged.append(dst)

        if not staged:
            img_paths: list[str] = []
            for ln in probe_text.splitlines():
                if "\t" in ln:
                    _, pth = ln.split("\t", 1)
                    if pth.lower().endswith((".png", ".jpg", ".jpeg", ".webp")):
                        img_paths.append(pth.strip())
            for i, remote_p in enumerate(img_paths[:3]):
                dst = img_dir / f"in_{i+1}_{pathlib.PurePosixPath(remote_p).name}"
                p = subprocess.run(
                    ["docker", "cp", f"{cid}:{remote_p}", str(dst)],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=15,
                    check=False,
                )
                if p.returncode == 0 and dst.is_file() and dst.stat().st_size > 0:
                    staged.append(dst)
        return staged

    def _build_prompt(
        self,
        cid: str,
        instruction: str,
        probe_text: str,
        work_dir: pathlib.Path,
        staged_images: list[pathlib.Path],
    ) -> str:
        gui_notes: list[str] = []
        if "HAS_GUI_TOKEN: yes" in probe_text:
            gui_notes.append(
                "- HTTP GUI API is live at `http://gui.local:8000` with Bearer token in `/app/.gui_token`:\n"
                "  * `GET /v1/screenshot` -> PNG image\n"
                "  * `POST /v1/action` JSON strictly uses key `\"type\"` (NOT `\"action\"`): "
                "`{\"type\":\"click\",\"x\":X,\"y\":Y}`, `{\"type\":\"double_click\",\"x\":X,\"y\":Y}`, "
                "`{\"type\":\"type\",\"text\":\"...\"}`, `{\"type\":\"key\",\"keys\":[\"ctrl\",\"a\"]}`, "
                "`{\"type\":\"scroll\",\"x\":X,\"y\":Y,\"dy\":-5}` (no `dx`, `dy != 0`).\n"
                "  * Batch actions in Python inside the container, copy `/tmp/shot.png` via `docker cp`, and inspect visually."
            )
        if "DISPLAY=" in probe_text:
            gui_notes.append(
                "- X11 desktop is live (`DISPLAY` shown below): use `xdotool` / `import -window root /tmp/shot.png` inside the container, "
                "and `docker cp` PNGs to inspect visually on the host if needed."
            )
        if staged_images:
            img_list = ", ".join(p.name for p in staged_images)
            gui_notes.append(f"- Initial image(s) already attached and saved in `{work_dir}\\images`: {img_list}.")
        gui_block = ("\n".join(gui_notes) + "\n") if gui_notes else ""

        return (
            f"Solve this benchmark task completely, accurately, and efficiently inside Docker container `{cid}`.\n"
            f"You have full access to your local scratch directory `{work_dir}` on Windows (write Python scripts, "
            "run host helpers, inspect PNGs copied from the container, and `docker cp` scripts/outputs).\n\n"
            "STRICT SAFETY RULES:\n"
            f"- All live task state (web/ERP APIs, databases, GUI actions, `/app/output/*`) lives inside container `{cid}`.\n"
            "- NEVER modify or delete original read-only data under `/app/files`, `/app/du_lieu_cu`, or `/app/backup`.\n"
            "- Write ALL required final deliverables to `/app/output/` inside the container (and perform any required web/API/GUI updates inside the container).\n"
            "- Do NOT edit files in `C:\\prc\\VNPT` or anywhere outside your scratch dir.\n"
            "- Always verify final outputs (read-back `/app/output/*`, verify API/DB/UI state after writes, double-check edge cases, dates, Vietnamese diacritics/encodings, rounding, and exact JSON/CSV/XLSX schema).\n\n"
            "EFFICIENCY TIPS (use full capability — don't start from zero):\n"
            f"- For multi-line Python inside the container, write a `.py` file in `{work_dir}`, `docker cp` it to `{cid}:/tmp/script.py`, and run `docker exec {cid} python3 /tmp/script.py` (or use `docker exec -i {cid} python3 -`).\n"
            "- Batch reads/inspection in ONE script instead of many tiny commands; handle legacy encodings (UTF-8 / TCVN3 / VNI / CP1258) carefully.\n"
            "- On web/ERP tasks, inspect actual HTML forms (`<form>`, hidden fields, CSRF) and JS handlers instead of guessing REST endpoints.\n"
            f"{gui_block}"
            "\nCONCISE ENVIRONMENT DOSSIER:\n"
            f"{probe_text[:5500]}\n\n"
            "TASK INSTRUCTION:\n"
            f"{instruction}\n\n"
            "End with a concise summary listing your method, exact numbers/records updated, and verified `/app/output/` files."
        )

    async def run(self, instruction: str, environment: BaseEnvironment, context: AgentContext) -> None:
        t0 = time.monotonic()
        self.logs_dir.mkdir(parents=True, exist_ok=True)
        model_arg = os.environ.get("REF_COPILOT_MODEL", "auto").strip() or "auto"
        raw_timeout = (
            os.environ.get("REF_COPILOT_TIMEOUT_SEC")
            or os.environ.get("REF_TIMEOUT")
            or "540"
        )
        timeout_sec = int(str(raw_timeout).strip() or "540")
        max_cont = str(os.environ.get("REF_COPILOT_MAX_CONTINUES", "40") or "40")

        cid = await self._find_container_id(environment)
        probe_res = await environment.exec(_PROBE_CMD, cwd="/app", timeout_sec=25)
        probe_text = (probe_res.stdout or "").strip()

        copilot_home_root = self.logs_dir.parent.parent.parent
        clean_copilot_home = _prepare_clean_copilot_home(copilot_home_root, self.logs_dir.parent.name)

        work_dir = pathlib.Path(tempfile.mkdtemp(prefix="ref_copilot_"))
        staged_images = await self._stage_initial_images(cid, environment, work_dir, probe_text)
        prompt = self._build_prompt(cid, instruction, probe_text, work_dir, staged_images)

        copilot_bin = (
            shutil.which("copilot.cmd")
            or shutil.which("copilot")
            or shutil.which("copilot.ps1")
            or "copilot"
        )
        trace_path = self.logs_dir / "copilot_trace.jsonl"
        stderr_path = self.logs_dir / "copilot_stderr.log"
        usage_path = self.logs_dir / "copilot_usage.json"
        last_msg_path = self.logs_dir / "last_message.txt"

        child_env = {k: v for k, v in os.environ.items() if not k.startswith("ORCA_")}
        child_env["COPILOT_HOME"] = str(clean_copilot_home)
        child_env["COPILOT_ALLOW_ALL"] = "true"
        child_env["PYTHONUTF8"] = "1"

        cmd = _build_copilot_cmd(
            copilot_bin,
            work_dir=work_dir,
            model=model_arg,
            max_cont=max_cont,
            usage_path=usage_path,
            images=staged_images,
        )

        rc: int | None = None
        timed_out = False
        steps: list[dict[str, Any]] = []
        used_model = f"copilot/{model_arg}"
        total_in = 0
        total_out = 0
        last_assistant = ""
        step_id = 0

        def _ingest_line(raw_ln: str) -> None:
            nonlocal step_id, total_in, total_out, last_assistant, used_model
            s = raw_ln.strip()
            if not s or not s.startswith("{"):
                return
            try:
                ev = json.loads(s)
            except ValueError:
                return
            if not isinstance(ev, dict):
                return

            etype = str(ev.get("type") or ev.get("event") or "event")
            data = ev.get("data") if isinstance(ev.get("data"), dict) else ev

            m = (
                data.get("chosenModel")
                or data.get("model")
                or ev.get("model")
            )
            if isinstance(m, str) and m.strip() and m.strip() != "auto":
                used_model = f"copilot/{m.strip()}"

            if etype in (
                "assistant.message",
                "assistant.reasoning",
                "tool.execution_start",
                "tool.execution_complete",
                "session.task_complete",
                "result",
                "message",
            ):
                step_id += 1
                msg_txt = ""
                if etype in ("assistant.message", "message"):
                    content = str(data.get("content") or data.get("message") or "").strip()
                    reqs = data.get("toolRequests")
                    if content:
                        last_assistant = content[:4000]
                        msg_txt = content[:4000]
                    elif isinstance(reqs, list) and reqs:
                        names = [str(r.get("name") or "") for r in reqs if isinstance(r, dict)]
                        msg_txt = f"toolRequests={names}"
                elif etype == "assistant.reasoning":
                    msg_txt = str(data.get("content") or "")[:1000]
                elif etype == "tool.execution_start":
                    tname = str(data.get("toolName") or "")
                    args_s = json.dumps(data.get("arguments") or {}, ensure_ascii=False)[:500]
                    msg_txt = f"{tname}: {args_s}"
                elif etype == "tool.execution_complete":
                    ok = data.get("success")
                    res_obj = data.get("result")
                    res_s = (
                        str(res_obj.get("content") or "")[:800]
                        if isinstance(res_obj, dict)
                        else str(res_obj or "")[:800]
                    )
                    msg_txt = f"ok={ok} -> {res_s}"
                elif etype == "session.task_complete":
                    summ = str(data.get("summary") or "").strip()
                    if summ and not last_assistant:
                        last_assistant = summ[:4000]
                    msg_txt = summ[:2000]
                elif etype == "result":
                    msg_txt = json.dumps(
                        {"exitCode": ev.get("exitCode"), "usage": ev.get("usage")},
                        ensure_ascii=False,
                    )[:1000]

                if msg_txt:
                    steps.append(
                        {
                            "step_id": step_id,
                            "timestamp": dt.datetime.now(dt.timezone.utc).isoformat(),
                            "source": "agent",
                            "model_name": used_model,
                            "message": f"[{etype}] {msg_txt}",
                        }
                    )

            usage = ev.get("usage") or (data.get("usage") if isinstance(data, dict) else None)
            if isinstance(usage, dict):
                total_in += int(usage.get("input_tokens") or usage.get("prompt_tokens") or usage.get("inputTokens") or 0)
                total_out += int(usage.get("output_tokens") or usage.get("completion_tokens") or usage.get("outputTokens") or 0)

        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                cwd=str(work_dir),
                env=child_env,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            if proc.stdin is not None:
                proc.stdin.write(prompt.encode("utf-8"))
                await proc.stdin.drain()
                proc.stdin.close()

            async def _drain_stderr() -> None:
                assert proc.stderr is not None
                with stderr_path.open("wb") as sf:
                    while True:
                        chunk = await proc.stderr.read(4096)
                        if not chunk:
                            break
                        sf.write(chunk)
                        sf.flush()

            async def _stream_stdout() -> None:
                assert proc.stdout is not None
                buf = b""
                with trace_path.open("w", encoding="utf-8", buffering=1) as tf:
                    while True:
                        chunk = await proc.stdout.read(65536)
                        if not chunk:
                            break
                        buf += chunk
                        while True:
                            nl = buf.find(b"\n")
                            if nl < 0:
                                break
                            line_b, buf = buf[: nl + 1], buf[nl + 1 :]
                            ln = line_b.decode("utf-8", errors="replace")
                            tf.write(ln)
                            tf.flush()
                            _ingest_line(ln)
                    if buf:
                        ln = buf.decode("utf-8", errors="replace")
                        tf.write(ln)
                        tf.flush()
                        _ingest_line(ln)

            err_task = asyncio.create_task(_drain_stderr())
            out_task = asyncio.create_task(_stream_stdout())
            try:
                await asyncio.wait_for(
                    asyncio.gather(out_task, err_task, proc.wait()),
                    timeout=timeout_sec,
                )
                rc = proc.returncode
            except asyncio.TimeoutError:
                timed_out = True
                _kill_process_tree(proc.pid)
                for t in (out_task, err_task):
                    t.cancel()
                await asyncio.gather(out_task, err_task, return_exceptions=True)
            except BaseException:
                _kill_process_tree(proc.pid)
                for t in (out_task, err_task):
                    t.cancel()
                await asyncio.gather(out_task, err_task, return_exceptions=True)
                raise
        finally:
            shutil.rmtree(work_dir, ignore_errors=True)
            shutil.rmtree(clean_copilot_home, ignore_errors=True)

        u_in, u_out, u_model = _extract_usage_metrics(usage_path)
        if u_in > total_in:
            total_in = u_in
        if u_out > total_out:
            total_out = u_out
        if u_model and used_model == f"copilot/{model_arg}":
            used_model = f"copilot/{u_model}"

        if last_assistant:
            last_msg_path.write_text(last_assistant, encoding="utf-8")

        elapsed = round(time.monotonic() - t0, 1)
        steps.append(
            {
                "step_id": step_id + 1,
                "timestamp": dt.datetime.now(dt.timezone.utc).isoformat(),
                "source": "system",
                "model_name": used_model,
                "message": f"rc={rc} timed_out={timed_out} elapsed={elapsed}s summary={last_assistant[:500]}",
            }
        )
        traj = {
            "schema_version": "ATIF-v1.8",
            "session_id": f"{self.logs_dir.parent.name}__{self.name()}",
            "agent": {"name": self.name(), "version": self.version(), "model_name": used_model},
            "steps": steps,
            "final_metrics": {
                "total_prompt_tokens": total_in,
                "total_completion_tokens": total_out,
                "total_tokens": total_in + total_out,
                "total_steps": len(steps),
            },
        }
        (self.logs_dir / "trajectory.json").write_text(
            json.dumps(traj, ensure_ascii=False, indent=2), encoding="utf-8"
        )

        try:
            dump_res = await environment.exec(
                "ls -la /app/output 2>/dev/null; echo '===WRITES==='; cat /tmp/work/writes.jsonl 2>/dev/null || true",
                cwd="/app",
                timeout_sec=10,
            )
            wd = self.logs_dir / "work_dump"
            wd.mkdir(parents=True, exist_ok=True)
            (wd / "container_tail.txt").write_text(dump_res.stdout or "", encoding="utf-8")
        except Exception:
            pass

        context.n_input_tokens = total_in
        context.n_output_tokens = total_out
