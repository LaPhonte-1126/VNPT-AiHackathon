"""Strong-model local reference agent using OpenAI Codex CLI (`gpt-6-luna`).

STRICTLY for local reference answers & trajectories inside `kit/jobs_ref/`.
NEVER pack or submit outputs from this agent to the VNPT Track 2 portal.

Key design choices (max capability, zero harness handicap):
- Uses a clean `CODEX_HOME` (auth.json only, `--ignore-user-config`, stripped `ORCA_*`)
  so user hooks (`~/.codex/hooks.json`) do NOT add 5-10s timeout stalls per tool call.
- Streams JSONL events live to `agent/codex_trace.jsonl` (never buffers all stdout in RAM).
- Gives the agent full upfront environment dossier, recursive file inventory, available
  host/container tool notes, optional pre-staged PNG/GUI screenshots (attached with `-i`),
  and unrestricted autonomy inside a scratch `work_dir` to write scripts, run parallel
  checks, inspect images natively, and push results into the Docker container.
- Never forces VNPT harness conventions or starting from zero.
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


def _prepare_clean_codex_home(base_dir: pathlib.Path, tag: str) -> pathlib.Path:
    """Create a per-trial writable CODEX_HOME outside system temp with auth.json only (no hooks)."""
    clean_home = base_dir / "_codex_homes" / tag
    clean_home.mkdir(parents=True, exist_ok=True)
    env_home = os.environ.get("CODEX_HOME", "").strip()
    candidates: list[pathlib.Path] = []
    if env_home:
        candidates.append(pathlib.Path(env_home) / "auth.json")
    candidates.append(pathlib.Path.home() / ".codex" / "auth.json")
    dst_auth = clean_home / "auth.json"
    for src_auth in candidates:
        if src_auth.is_file():
            shutil.copy2(src_auth, dst_auth)
            break
    return clean_home


def _build_codex_cmd(
    codex_bin: str,
    *,
    work_dir: pathlib.Path,
    last_msg_path: pathlib.Path,
    model: str,
    effort: str,
    images: list[pathlib.Path],
) -> tuple[list[str], str]:
    args: list[str] = [
        "exec",
        "--ephemeral",
        "--skip-git-repo-check",
        "--ignore-user-config",
        "--dangerously-bypass-approvals-and-sandbox",
        "--json",
        "--color",
        "never",
        "-C",
        str(work_dir),
        "-o",
        str(last_msg_path),
    ]
    if model:
        args += ["-m", model]
    if effort:
        args += ["--effort", effort]
    for img in images:
        args += ["-i", str(img)]
    args.append("-")
    if codex_bin.lower().endswith((".ps1", ".cmd", ".bat")):
        quoted = " ".join("'" + a.replace("'", "''") + "'" for a in args)
        return (
            [
                "powershell.exe",
                "-NoProfile",
                "-NonInteractive",
                "-Command",
                f"& '{codex_bin}' {quoted}",
            ],
            "shell",
        )
    return ([codex_bin, *args], "direct")


class RefCodexAgent(BaseAgent):
    """Runs OpenAI Codex CLI (`gpt-6-luna`) on host with full capability against Harbor Docker."""

    @staticmethod
    def name() -> str:
        return "ref-codex"

    def version(self) -> str:
        return "1.0.0"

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
        """Pre-stage initial GUI screenshot or up to 3 small PNGs so Codex can see immediately."""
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
            # Stage up to 3 image inputs under /app/files so Codex sees them immediately on turn 1.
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
                "  * You can batch multiple actions in one Python script, copy `/tmp/shot.png` to host via `docker cp`, and inspect visually!"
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
            f"You have full access to your local scratch directory `{work_dir}` on Windows (feel free to write Python scripts, "
            "run parallel host helpers, inspect PNGs copied from the container, and `docker cp` scripts/outputs).\n\n"
            "STRICT SAFETY RULES:\n"
            f"- All live task state (web/ERP APIs, databases, GUI actions, `/app/output/*`) lives inside container `{cid}`.\n"
            "- NEVER modify or delete original read-only data under `/app/files`, `/app/du_lieu_cu`, or `/app/backup`.\n"
            "- Write ALL required final deliverables to `/app/output/` inside the container (and perform any required web/API/GUI updates inside the container).\n"
            "- Do NOT edit files in `C:\\prc\\VNPT` or anywhere outside your scratch dir.\n"
            "- Always verify final outputs (read-back `/app/output/*`, verify API/DB/UI state after writes, double-check edge cases, dates, Vietnamese diacritics/encodings, rounding, and exact JSON/CSV/XLSX schema).\n\n"
            "EFFICIENCY TIPS (use full capability — don't start from zero):\n"
            f"- For multi-line Python inside the container, use `docker exec -i {cid} python3 -` or write to `{work_dir}` and `docker cp`.\n"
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
        model = os.environ.get("REF_CODEX_MODEL", "gpt-6-luna").strip()
        effort = os.environ.get("REF_CODEX_EFFORT", "high").strip()
        timeout_sec = int(os.environ.get("REF_CODEX_TIMEOUT_SEC", "540") or "540")

        cid = await self._find_container_id(environment)
        probe_res = await environment.exec(_PROBE_CMD, cwd="/app", timeout_sec=25)
        probe_text = (probe_res.stdout or "").strip()

        codex_home_root = self.logs_dir.parent.parent.parent
        clean_codex_home = _prepare_clean_codex_home(codex_home_root, self.logs_dir.parent.name)

        work_dir = pathlib.Path(tempfile.mkdtemp(prefix="ref_codex_"))
        staged_images = await self._stage_initial_images(cid, environment, work_dir, probe_text)
        prompt = self._build_prompt(cid, instruction, probe_text, work_dir, staged_images)

        codex_bin = shutil.which("codex.cmd") or shutil.which("codex") or shutil.which("codex.ps1") or "codex"
        trace_path = self.logs_dir / "codex_trace.jsonl"
        stderr_path = self.logs_dir / "codex_stderr.log"
        last_msg_path = self.logs_dir / "last_message.txt"

        child_env = {k: v for k, v in os.environ.items() if not k.startswith("ORCA_")}
        child_env["CODEX_HOME"] = str(clean_codex_home)
        child_env["PYTHONUTF8"] = "1"

        cmd, _ = _build_codex_cmd(
            codex_bin,
            work_dir=work_dir,
            last_msg_path=last_msg_path,
            model=model,
            effort=effort,
            images=staged_images,
        )

        rc: int | None = None
        timed_out = False
        steps: list[dict[str, Any]] = []
        used_model = f"codex/{model or 'default'}"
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
            etype = str(ev.get("type") or "event")
            if isinstance(ev.get("model"), str) and ev["model"].strip():
                used_model = f"codex/{ev['model'].strip()}"
            if etype == "turn.completed":
                u = ev.get("usage")
                if isinstance(u, dict):
                    total_in += int(u.get("input_tokens") or 0) + int(u.get("cached_input_tokens") or 0)
                    total_out += int(u.get("output_tokens") or 0)
            elif etype in ("item.completed", "item.started"):
                item = ev.get("item") if isinstance(ev.get("item"), dict) else {}
                itype = str(item.get("type") or "")
                if etype == "item.completed" and itype in ("agent_message", "command_execution", "reasoning", "file_change"):
                    step_id += 1
                    if itype == "agent_message":
                        msg_txt = str(item.get("text") or "")[:4000]
                        if msg_txt:
                            last_assistant = msg_txt
                    elif itype == "command_execution":
                        cmd_s = str(item.get("command") or "")[:300]
                        ec = item.get("exit_code")
                        out_s = str(item.get("aggregated_output") or "")[:800]
                        msg_txt = f"cmd(rc={ec}): {cmd_s} -> {out_s}"
                    elif itype == "reasoning":
                        msg_txt = str(item.get("text") or "")[:1000]
                    else:
                        msg_txt = json.dumps(item.get("changes") or item, ensure_ascii=False)[:1000]
                    steps.append({
                        "step_id": step_id,
                        "timestamp": dt.datetime.now(dt.timezone.utc).isoformat(),
                        "source": "agent",
                        "model_name": used_model,
                        "message": f"[{itype}] {msg_txt}",
                    })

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

            stderr_chunks: list[bytes] = []

            async def _drain_stderr() -> None:
                assert proc.stderr is not None
                with stderr_path.open("wb") as sf:
                    while True:
                        chunk = await proc.stderr.read(4096)
                        if not chunk:
                            break
                        sf.write(chunk)
                        sf.flush()
                        if len(stderr_chunks) < 20:
                            stderr_chunks.append(chunk)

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
                            line_b, buf = buf[:nl + 1], buf[nl + 1:]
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
                await asyncio.wait_for(asyncio.gather(out_task, err_task, proc.wait()), timeout=timeout_sec)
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
            shutil.rmtree(clean_codex_home, ignore_errors=True)

        if not last_assistant and last_msg_path.is_file():
            last_assistant = last_msg_path.read_text(encoding="utf-8", errors="replace")[:4000]

        elapsed = round(time.monotonic() - t0, 1)
        steps.append({
            "step_id": step_id + 1,
            "timestamp": dt.datetime.now(dt.timezone.utc).isoformat(),
            "source": "system",
            "model_name": used_model,
            "message": f"rc={rc} timed_out={timed_out} elapsed={elapsed}s summary={last_assistant[:500]}",
        })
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
        (self.logs_dir / "trajectory.json").write_text(json.dumps(traj, ensure_ascii=False, indent=2), encoding="utf-8")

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
