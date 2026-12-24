"""Container environment probing, schema preview, and small parsing helpers."""
from __future__ import annotations

import ast
import re
from typing import Any

from .config import TASK_SOFT_BUDGET_SEC

ENV_PROBE_CMD = (
    "ls -la /app && ls -la /app/files 2>/dev/null || true; "
    "echo '___VNPT_ENV___'; "
    "python3 - <<'EOF'\n"
    "import importlib.util, os, shutil\n"
    "cmds = [c for c in ('tesseract','pdftotext','pdftoppm','libreoffice','convert','xdotool','jq') if shutil.which(c)]\n"
    "no_cmds = [c for c in ('tesseract','pdftotext','pdftoppm','libreoffice','convert','xdotool','jq') if not shutil.which(c)]\n"
    "pkgs = [p for p in ('openpyxl','PIL','pypdf','pandas','requests','fitz') if importlib.util.find_spec(p)]\n"
    "no_pkgs = [p for p in ('openpyxl','PIL','pypdf','pandas','requests','fitz') if not importlib.util.find_spec(p)]\n"
    "surf = []\n"
    "if os.path.exists('/app/.session'): surf.append('session=/app/.session')\n"
    "if os.path.exists('/app/.gui_token'): surf.append('gui_api=/app/.gui_token')\n"
    "if os.environ.get('DISPLAY'): surf.append('x11=' + os.environ['DISPLAY'])\n"
    "print('CLI_OK=' + ','.join(cmds or ['none']))\n"
    "print('CLI_NO=' + ','.join(no_cmds or ['none']))\n"
    "print('PKG_OK=' + ','.join(pkgs or ['none']))\n"
    "print('PKG_NO=' + ','.join(no_pkgs or ['none']))\n"
    "print('SURF=' + ','.join(surf or ['cli_only']))\n"
    "hosts = []\n"
    "try:\n"
    "  for ln in open('/etc/hosts', encoding='utf-8', errors='replace'):\n"
    "    s = ln.split('#', 1)[0].split()\n"
    "    if len(s) >= 2:\n"
    "      for h in s[1:]:\n"
    "        if h not in ('localhost','ip6-localhost','ip6-loopback','ip6-allnodes','ip6-allrouters') and ('.' in h or h.endswith('local')):\n"
    "          if h not in hosts: hosts.append(h)\n"
    "except OSError: pass\n"
    "print('HOSTS=' + ','.join(hosts[:12] or ['none']))\n"
    "afiles = []\n"
    "for dp, dns, fns in os.walk('/app'):\n"
    "  dns[:] = [d for d in sorted(dns) if not d.startswith('.') and d != 'output' and d != '__pycache__']\n"
    "  rel_depth = dp.count(os.sep) - '/app'.count(os.sep)\n"
    "  if rel_depth >= 3: dns[:] = []\n"
    "  for fn in sorted(fns):\n"
    "    if fn.startswith('.'): continue\n"
    "    afiles.append(os.path.join(dp, fn))\n"
    "    if len(afiles) >= 30: break\n"
    "  if len(afiles) >= 30: break\n"
    "print('APP_FILES=' + '|'.join(afiles))\n"
    "import json, subprocess, time, zipfile, xml.etree.ElementTree as ET\n"
    "schemas, t_start = [], time.monotonic()\n"
    "for fp in afiles:\n"
    "  if len(schemas) >= 8 or (time.monotonic() - t_start) > 4.0: break\n"
    "  fl = fp.lower()\n"
    "  try:\n"
    "    if fl.endswith('.xlsx') and zipfile.is_zipfile(fp):\n"
    "      with zipfile.ZipFile(fp) as zf:\n"
    "        if 'xl/workbook.xml' in zf.namelist():\n"
    "          root = ET.fromstring(zf.read('xl/workbook.xml'))\n"
    "          names = [el.attrib.get('name','') for el in root.iter() if el.tag.endswith('}sheet') and el.attrib.get('name')]\n"
    "          if names: schemas.append(f'{fp}: sheets=' + ','.join(names[:8]))\n"
    "    elif fl.endswith(('.csv', '.tsv')):\n"
    "      with open(fp, 'r', encoding='utf-8-sig', errors='replace') as f:\n"
    "        hdr = f.readline().strip()[:140]\n"
    "        cnt = 1\n"
    "        for _ in f:\n"
    "          cnt += 1\n"
    "          if cnt > 20000: break\n"
    "      cstr = f'{cnt}+' if cnt > 20000 else str(cnt)\n"
    "      schemas.append(f'{fp}: ~{cstr} lines, hdr={hdr}')\n"
    "    elif fl.endswith('.json') and os.path.getsize(fp) <= 262144:\n"
    "      data = json.load(open(fp, encoding='utf-8-sig', errors='replace'))\n"
    "      if isinstance(data, list): schemas.append(f'{fp}: json list[{len(data)}]')\n"
    "      elif isinstance(data, dict): schemas.append(f'{fp}: json dict keys=' + ','.join(list(data.keys())[:8]))\n"
    "    elif fl.endswith('.pdf') and shutil.which('pdfinfo'):\n"
    "      r = subprocess.run(['pdfinfo', fp], capture_output=True, text=True, timeout=3)\n"
    "      for ln in (r.stdout or '').splitlines():\n"
    "        if ln.startswith('Pages:'):\n"
    "          schemas.append(f'{fp}: pdf {ln.split(\":\",1)[1].strip()}p'); break\n"
    "  except Exception: pass\n"
    "if schemas: print('FILE_SCHEMA=' + ' || '.join(s[:140] for s in schemas))\n"
    "EOF"
)


def _extract_probe_files(raw: str) -> list[str]:
    """Extract ground-truth file paths discovered by ENV_PROBE_CMD."""
    if "___VNPT_ENV___" not in raw:
        return []
    _, probe_part = raw.split("___VNPT_ENV___", 1)
    for line in probe_part.splitlines():
        if line.startswith("APP_FILES="):
            val = line.split("=", 1)[1].strip()
            return [p.strip() for p in val.split("|") if p.strip()]
    return []


def _extract_probe_surfaces(raw: str) -> tuple[bool, bool, bool]:
    """Return (probed, has_gui_api, has_x11) from ENV_PROBE_CMD output."""
    if "___VNPT_ENV___" not in raw:
        return False, True, True
    _, probe_part = raw.split("___VNPT_ENV___", 1)
    for line in probe_part.splitlines():
        if line.startswith("SURF="):
            val = line.split("=", 1)[1].strip()
            return True, ("gui_api=" in val), ("x11=" in val)
    return False, True, True


def _extract_probe_hosts(raw: str) -> list[str]:
    """Extract non-localhost hostnames from ENV_PROBE_CMD output."""
    if "___VNPT_ENV___" not in raw:
        return []
    _, probe_part = raw.split("___VNPT_ENV___", 1)
    for line in probe_part.splitlines():
        if line.startswith("HOSTS="):
            val = line.split("=", 1)[1].strip()
            if val and val != "none":
                return [h.strip() for h in val.split(",") if h.strip()]
    return []


def _extract_probe_schema(raw: str) -> str:
    """Extract lightweight file-structure summary lines from ENV_PROBE_CMD output."""
    if "___VNPT_ENV___" not in raw:
        return ""
    _, probe_part = raw.split("___VNPT_ENV___", 1)
    for line in probe_part.splitlines():
        if line.startswith("FILE_SCHEMA="):
            val = line.split("=", 1)[1].strip()
            if val:
                return "\n".join(f"- {s.strip()}" for s in val.split("||") if s.strip())
    return ""


_OUTPUT_PATH_RE = re.compile(r"/app/output/[^\s'\"`,;)\]>]+")


def _extract_expected_outputs(instruction: str) -> list[str]:
    """Extract explicitly requested `/app/output/...` filenames from the task instruction."""
    seen: list[str] = []
    for m in _OUTPUT_PATH_RE.finditer(instruction or ""):
        p = m.group(0).rstrip(".:;")
        if p and not p.endswith("/") and p not in seen:
            seen.append(p)
    return seen[:12]


def _format_env_probe(raw: str) -> tuple[str, str, str]:
    """Split ls output and probe block -> (ls_part, intro_block, compact_hint)."""
    if "___VNPT_ENV___" not in raw:
        return raw.strip(), "", ""
    ls_part, probe_part = raw.split("___VNPT_ENV___", 1)
    kv: dict[str, str] = {}
    for line in probe_part.splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            kv[k.strip()] = v.strip()
    cli_ok = kv.get("CLI_OK", "?")
    cli_no = kv.get("CLI_NO", "none")
    pkg_ok = kv.get("PKG_OK", "?")
    pkg_no = kv.get("PKG_NO", "none")
    surf = kv.get("SURF", "?")
    hosts = kv.get("HOSTS", "none")
    intro = (
        f"Môi trường có sẵn: công cụ=[{cli_ok}] | gói Python=[{pkg_ok}] | bề mặt=[{surf}]"
        + (f" | hosts=[{hosts}]" if hosts and hosts != "none" else "")
        + ".\n"
        f"KHÔNG có (đừng gọi thử): công cụ=[{cli_no}] | gói Python=[{pkg_no}]."
    )
    hint = f"bề mặt=[{surf}], thiếu=[{cli_no}; {pkg_no}]"
    return ls_part.strip(), intro, hint


def _check_py_syntax(path: str, content: str) -> str | None:
    """Validate Python source on the host via ast.parse; return concise warning or None."""
    if not path.lower().endswith(".py"):
        return None
    try:
        ast.parse(content, filename=path)
        return None
    except SyntaxError as exc:
        line_txt = (exc.text or "").strip()[:120]
        return (
            f"CẢNH BÁO CÚ PHÁP PYTHON dòng {exc.lineno}, cột {exc.offset}: {exc.msg}"
            + (f" (`{line_txt}`)" if line_txt else "")
            + ". Hãy sửa ngay bằng `edit_file`/`write_file` trước khi chạy."
        )


def _safe_int(value: Any, default: int) -> int:
    try:
        return int(value) if value is not None else default
    except (TypeError, ValueError):
        return default


def _cap_timeout(requested: Any, remaining_sec: float, *, default: int = 45, hard_cap: int = 60) -> int:
    req = max(5, min(_safe_int(requested, default), hard_cap))
    return max(5, min(req, int(max(5.0, remaining_sec))))
