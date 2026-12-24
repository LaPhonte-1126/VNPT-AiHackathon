"""Resource probe parsing, job notifications, and stdlib file-inspection script builders."""
from __future__ import annotations

import json
import re
from typing import Any

def parse_resource_probe(text: str) -> dict[str, Any]:
    """Parse CPU/RAM probe output from container (/proc/meminfo + nproc)."""
    info = {"cpu_count": 2, "mem_total_mb": 2048, "mem_avail_mb": 1024, "load_1m": 0.0}
    for line in (text or "").splitlines():
        line = line.strip()
        if line.startswith("CPU="):
            try:
                info["cpu_count"] = max(1, int(line[4:]))
            except ValueError:
                pass
        elif line.startswith("MEM_TOTAL_KB="):
            try:
                info["mem_total_mb"] = max(1, int(line[13:]) // 1024)
            except ValueError:
                pass
        elif line.startswith("MEM_AVAIL_KB="):
            try:
                info["mem_avail_mb"] = max(0, int(line[13:]) // 1024)
            except ValueError:
                pass
        elif line.startswith("LOAD1="):
            try:
                info["load_1m"] = float(line[6:])
            except ValueError:
                pass
    return info


def can_spawn_job(
    probe: dict[str, Any],
    running_count: int,
    *,
    mem_mb_est: int = 256,
    hard_max_jobs: int = 4,
) -> tuple[bool, str]:
    """Resource gate deciding whether it is safe to spawn another background process."""
    cpu = max(1, int(probe.get("cpu_count", 2)))
    max_jobs = min(hard_max_jobs, max(2, cpu))
    if running_count >= max_jobs:
        return False, f"Đang chạy {running_count}/{max_jobs} tác vụ nền (chạm giới hạn CPU)."
    avail = int(probe.get("mem_avail_mb", 1024))
    need = max(256, int(mem_mb_est))
    # Keep at least 256 MB safety headroom for container OS + verifier
    if avail < need + 256:
        return False, f"RAM trống chỉ còn {avail} MB, không đủ an toàn cho tác vụ ước tính {need} MB (+256 MB dự phòng)."
    return True, f"OK (running={running_count}/{max_jobs}, mem_avail={avail}MB, cpu={cpu})"


def format_job_notifications(events: list[dict[str, Any]]) -> str:
    """Format newly finished background jobs for prompt injection (no 4-job cap, always includes log path)."""
    if not events:
        return ""
    lines = ["[KẾT QUẢ TÁC VỤ NỀN VỪA HOÀN TẤT]"]
    for ev in events:
        jid = ev.get("id", "?")
        label = ev.get("label") or ""
        rc = str(ev.get("rc", "?"))
        dur = ev.get("duration_s", 0.0)
        out_path = ev.get("out_path") or ""
        raw_tail = (ev.get("tail") or "").strip()
        lbl = f" ({label})" if label else ""
        log_note = f" | log={out_path}" if out_path else ""
        if rc != "0":
            snippet = raw_tail[-1000:] if raw_tail else "(không có output)"
            lines.append(f"- job={jid}{lbl} rc={rc} t={dur:.1f}s{log_note}\n{snippet}")
        else:
            snippet = raw_tail.replace("\n", " | ")[:260]
            lines.append(f"- job={jid}{lbl} rc={rc} t={dur:.1f}s{log_note}: {snippet or '(không có output)'}")
    return "\n".join(lines)


def build_excel_inspect_py(path: str, sheet: str | None, start_row: int, max_rows: int, query: str | None) -> str:
    """Return a self-contained Python snippet for rich XLSX/XLS inspection (schema + sample + formula check)."""
    cfg = json.dumps(
        {"path": path, "sheet": sheet, "start_row": max(1, start_row), "max_rows": max(1, min(max_rows, 200)), "query": query},
        ensure_ascii=False,
    )
    return (
        "import itertools, json, os, shutil, subprocess, sys, tempfile\n"
        f"cfg = json.loads({cfg!r})\n"
        "p, sh, sr, mr, q = cfg['path'], cfg['sheet'], cfg['start_row'], cfg['max_rows'], cfg['query']\n"
        "try:\n"
        "  import openpyxl\n"
        "except ImportError:\n"
        "  print('ERR:Thiếu openpyxl trong container.'); sys.exit(1)\n"
        "tmp_dir = None\n"
        "target = p\n"
        "if p.lower().endswith('.xls'):\n"
        "  tmp_dir = tempfile.mkdtemp(prefix='lo_xls_')\n"
        "  try:\n"
        "    subprocess.run(['libreoffice','--headless','--convert-to','xlsx','--outdir',tmp_dir,p], check=False, timeout=20, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
        "    conv = os.path.join(tmp_dir, os.path.splitext(os.path.basename(p))[0] + '.xlsx')\n"
        "    if not os.path.isfile(conv): print('ERR:Không chuyển được tệp .xls sang .xlsx'); sys.exit(1)\n"
        "    target = conv\n"
        "  except Exception as e:\n"
        "    shutil.rmtree(tmp_dir, ignore_errors=True); print(f'ERR:{e}'); sys.exit(1)\n"
        "try:\n"
        "  wb_f = openpyxl.load_workbook(target, read_only=True, data_only=False)\n"
        "  wb_v = openpyxl.load_workbook(target, read_only=True, data_only=True)\n"
        "  print('SHEETS:', ', '.join(f'{n} ({wb_f[n].max_row}r x {wb_f[n].max_column}c)' for n in wb_f.sheetnames))\n"
        "  target_sheets = [sh] if (sh and sh in wb_f.sheetnames) else wb_f.sheetnames[:3]\n"
        "  if q:\n"
        "    ql = q.lower(); hits = 0\n"
        "    print(f'QUERY={q!r}:')\n"
        "    for n in wb_v.sheetnames:\n"
        "      for ridx, row in enumerate(wb_v[n].iter_rows(max_row=2000, values_only=True), 1):\n"
        "        txt = ' | '.join('' if c is None else str(c) for c in row)\n"
        "        if ql in txt.lower():\n"
        "          print(f'  [{n} R{ridx}] {txt[:220]}')\n"
        "          hits += 1\n"
        "          if hits >= 40: break\n"
        "      if hits >= 40: break\n"
        "    print(f'TOTAL_HITS={hits}')\n"
        "  else:\n"
        "    for n in target_sheets:\n"
        "      ws_f, ws_v = wb_f[n], wb_v[n]\n"
        "      print(f'\\n--- Sheet: {n} (rows {sr}..{sr + mr - 1}) ---')\n"
        "      uncached = 0\n"
        "      for ridx, (rf, rv) in enumerate(itertools.zip_longest(ws_f.iter_rows(values_only=True), ws_v.iter_rows(values_only=True), fillvalue=()), 1):\n"
        "        for cf, cv in itertools.zip_longest(rf, rv, fillvalue=None):\n"
        "          if isinstance(cf, str) and cf.startswith('=') and cv is None:\n"
        "            uncached += 1\n"
        "        if ridx == 1 or (sr <= ridx < sr + mr):\n"
        "          if any(c is not None and str(c).strip() != '' for c in rv) or ridx == 1:\n"
        "            vals = [c if c is not None else '' for c in rv[:14]]\n"
        "            extra = f' ... (+{len(rv) - 14} more cols)' if len(rv) > 14 else ''\n"
        "            print(f'R{ridx}: {vals}{extra}')\n"
        "        if ridx > max(sr + mr + 5, 500):\n"
        "          break\n"
        "      if uncached:\n"
        "        print(f'NOTE: Phát hiện {uncached} ô công thức chưa có giá trị tính sẵn (data_only=True là None).')\n"
        "  wb_f.close(); wb_v.close()\n"
        "finally:\n"
        "  if tmp_dir: shutil.rmtree(tmp_dir, ignore_errors=True)\n"
    )


def build_text_read_py(path: str, start_line: int, max_lines: int) -> str:
    """Return a Python snippet reading text with strict Vietnamese encoding fallback."""
    cfg = json.dumps({"path": path, "start_line": max(1, start_line), "max_lines": max(1, min(max_lines, 500))}, ensure_ascii=False)
    return (
        "import json\n"
        f"cfg = json.loads({cfg!r})\n"
        "p, s, m = cfg['path'], cfg['start_line'], cfg['max_lines']\n"
        "raw = open(p, 'rb').read()\n"
        "txt, used = None, 'utf-8'\n"
        "for enc in ('utf-8-sig', 'utf-8', 'cp1258', 'cp1252'):\n"
        "  try:\n"
        "    txt = raw.decode(enc, errors='strict'); used = enc; break\n"
        "  except UnicodeDecodeError:\n"
        "    continue\n"
        "if txt is None:\n"
        "  txt = raw.decode('utf-8', errors='replace'); used = 'utf-8(replace)'\n"
        "lines = txt.splitlines(keepends=True)\n"
        "end = min(len(lines), s - 1 + m)\n"
        "print(f'TOTAL_LINES={len(lines)} SHOWING={s}-{end} ENCODING={used}')\n"
        "for i in range(s - 1, end): print(f'{i+1}: {lines[i]}', end='' if lines[i].endswith('\\n') else '\\n')\n"
    )


def build_docx_inspect_py(path: str, start_line: int, max_lines: int, query: str | None) -> str:
    """Return a stdlib-only Python snippet extracting paragraphs and tables from a .docx file."""
    cfg = json.dumps(
        {"path": path, "start_line": max(1, start_line), "max_lines": max(1, min(max_lines, 500)), "query": query},
        ensure_ascii=False,
    )
    return (
        "import json, zipfile, xml.etree.ElementTree as ET\n"
        f"cfg = json.loads({cfg!r})\n"
        "p, s, m, q = cfg['path'], cfg['start_line'], cfg['max_lines'], cfg['query']\n"
        "ns = '{http://schemas.openxmlformats.org/wordprocessingml/2006/main}'\n"
        "lines = []\n"
        "with zipfile.ZipFile(p, 'r') as zf:\n"
        "  root = ET.fromstring(zf.read('word/document.xml'))\n"
        "body = root.find(f'{ns}body')\n"
        "if body is not None:\n"
        "  for child in body:\n"
        "    if child.tag == f'{ns}p':\n"
        "      t = ''.join(x.text or '' for x in child.iter(f'{ns}t')).strip()\n"
        "      if t: lines.append(t)\n"
        "    elif child.tag == f'{ns}tbl':\n"
        "      for tr in child.findall(f'{ns}tr'):\n"
        "        cells = [' '.join(''.join(x.text or '' for x in pr.iter(f'{ns}t')).strip() for pr in tc.findall(f'{ns}p')).strip() for tc in tr.findall(f'{ns}tc')]\n"
        "        if any(cells): lines.append(' | '.join(cells))\n"
        "if q:\n"
        "  ql = q.lower(); hits = 0\n"
        "  print(f'DOCX TOTAL_LINES={len(lines)} QUERY={q!r}')\n"
        "  for i, ln in enumerate(lines):\n"
        "    if ql in ln.lower():\n"
        "      print(f'>{i+1}: {ln[:300]}')\n"
        "      hits += 1\n"
        "      if hits >= 40: break\n"
        "  print(f'TOTAL_HITS={hits}')\n"
        "else:\n"
        "  end = min(len(lines), s - 1 + m)\n"
        "  print(f'DOCX TOTAL_LINES={len(lines)} SHOWING={s}-{end}')\n"
        "  for i in range(s - 1, end): print(f'{i+1}: {lines[i]}')\n"
    )


def build_text_query_py(path: str, query: str, max_hits: int = 40) -> str:
    """Return a Python snippet searching a text/code/log/JSONL file with encoding detection and smart long-line slicing."""
    cfg = json.dumps({"path": path, "query": query, "max_hits": max_hits}, ensure_ascii=False)
    return (
        "import json\n"
        f"cfg = json.loads({cfg!r})\n"
        "p, ql, mh = cfg['path'], cfg['query'].lower(), cfg['max_hits']\n"
        "raw = open(p, 'rb').read()\n"
        "txt = None\n"
        "for enc in ('utf-8-sig', 'utf-8', 'cp1258', 'cp1252'):\n"
        "  try:\n"
        "    txt = raw.decode(enc, errors='strict'); break\n"
        "  except UnicodeDecodeError:\n"
        "    continue\n"
        "if txt is None:\n"
        "  txt = raw.decode('utf-8', errors='replace')\n"
        "lines = txt.splitlines(keepends=True)\n"
        "print(f'TOTAL_LINES={len(lines)} QUERY={cfg[\"query\"]!r}')\n"
        "def _clip(line, pos):\n"
        "  s = line.rstrip('\\r\\n')\n"
        "  if len(s) <= 400: return s\n"
        "  a, b = max(0, pos - 180), min(len(s), pos + len(ql) + 180)\n"
        "  return ('…' if a > 0 else '') + s[a:b] + ('…' if b < len(s) else '')\n"
        "hits = 0\n"
        "for i, ln in enumerate(lines):\n"
        "  pos = ln.lower().find(ql)\n"
        "  if pos >= 0:\n"
        "    if len(ln) > 400:\n"
        "      print(f'>{i+1}: {_clip(ln, pos)}')\n"
        "    else:\n"
        "      lo, hi = max(0, i - 1), min(len(lines), i + 2)\n"
        "      for j in range(lo, hi):\n"
        "        mark = '>' if j == i else ' '\n"
        "        s = lines[j].rstrip('\\r\\n')\n"
        "        print(f'{mark}{j+1}: {s[:400]}')\n"
        "    print('---')\n"
        "    hits += 1\n"
        "    if hits >= mh: break\n"
        "print(f'TOTAL_HITS={hits}')\n"
    )
