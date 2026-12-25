"""Resource probe parsing, job notifications, and stdlib file-inspection script builders."""
from __future__ import annotations

import json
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
    """Return a self-contained Python snippet for rich XLSX/XLS inspection (openpyxl with stdlib vnpt_kit fallback)."""
    cfg = json.dumps(
        {"path": path, "sheet": sheet, "start_row": max(1, start_row), "max_rows": max(1, min(max_rows, 200)), "query": query},
        ensure_ascii=False,
    )
    return (
        "import itertools, json, os, shutil, subprocess, sys, tempfile\n"
        f"cfg = json.loads({cfg!r})\n"
        "p, sh, sr, mr, q = cfg['path'], cfg['sheet'], cfg['start_row'], cfg['max_rows'], cfg['query']\n"
        "tmp_dir = None\n"
        "target = p\n"
        "try:\n"
        "  if p.lower().endswith('.xls'):\n"
        "    tmp_dir = tempfile.mkdtemp(prefix='lo_xls_')\n"
        "    try:\n"
        "      subprocess.run(['libreoffice','--headless','--convert-to','xlsx','--outdir',tmp_dir,p], check=False, timeout=20, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
        "      conv = os.path.join(tmp_dir, os.path.splitext(os.path.basename(p))[0] + '.xlsx')\n"
        "      if not os.path.isfile(conv): print('ERR:Không chuyển được tệp .xls sang .xlsx'); sys.exit(1)\n"
        "      target = conv\n"
        "    except Exception as e:\n"
        "      print(f'ERR:{e}'); sys.exit(1)\n"
        "  try:\n"
        "    import openpyxl\n"
        "    has_openpyxl = True\n"
        "  except ImportError:\n"
        "    has_openpyxl = False\n"
        "  if has_openpyxl:\n"
        "    wb_f = openpyxl.load_workbook(target, read_only=True, data_only=False)\n"
        "    wb_v = openpyxl.load_workbook(target, read_only=True, data_only=True)\n"
        "    print('SHEETS:', ', '.join(f'{n} ({wb_f[n].max_row}r x {wb_f[n].max_column}c)' for n in wb_f.sheetnames))\n"
        "    if sh and sh not in wb_f.sheetnames:\n"
        "      print(f'ERR:Không tìm thấy sheet {sh!r}. Có sẵn: {wb_f.sheetnames}')\n"
        "      wb_f.close(); wb_v.close(); sys.exit(1)\n"
        "    target_sheets = [sh] if sh else wb_f.sheetnames[:3]\n"
        "    if q:\n"
        "      import re as _re\n"
        "      ql = q.lower(); hits = 0\n"
        "      print(f'QUERY={q!r}:')\n"
        "      rows_all = []\n"
        "      for n in wb_v.sheetnames:\n"
        "        for ridx, row in enumerate(wb_v[n].iter_rows(max_row=2000, values_only=True), 1):\n"
        "          txt = ' | '.join('' if c is None else str(c) for c in row)\n"
        "          rows_all.append((n, ridx, txt))\n"
        "          if ql in txt.lower():\n"
        "            print(f'  [{n} R{ridx}] {txt[:220]}')\n"
        "            hits += 1\n"
        "            if hits >= 40: break\n"
        "        if hits >= 40: break\n"
        "      if hits == 0:\n"
        "        toks = list(dict.fromkeys(t for t in _re.split(r'[\\s,;:|]+', ql) if len(t) >= 2))\n"
        "        if len(toks) > 1:\n"
        "          scored = []\n"
        "          for n, ridx, txt in rows_all:\n"
        "            tl = txt.lower(); sc = sum(1 for t in toks if t in tl)\n"
        "            if sc > 0: scored.append((sc, n, ridx, txt))\n"
        "          scored.sort(key=lambda x: (-x[0], x[1], x[2]))\n"
        "          min_sc = 2 if len(toks) >= 3 and any(x[0] >= 2 for x in scored) else 1\n"
        "          print(f'MODE=MULTI_TOKEN tokens={toks[:10]}')\n"
        "          for sc, n, ridx, txt in scored:\n"
        "            if sc < min_sc: break\n"
        "            print(f'  [{n} R{ridx} +{sc}] {txt[:220]}')\n"
        "            hits += 1\n"
        "            if hits >= 40: break\n"
        "      print(f'TOTAL_HITS={hits}')\n"
        "    else:\n"
        "      for n in target_sheets:\n"
        "        ws_f, ws_v = wb_f[n], wb_v[n]\n"
        "        print(f'\\n--- Sheet: {n} (rows {sr}..{sr + mr - 1}) ---')\n"
        "        uncached = 0\n"
        "        for ridx, (rf, rv) in enumerate(itertools.zip_longest(ws_f.iter_rows(values_only=True), ws_v.iter_rows(values_only=True), fillvalue=()), 1):\n"
        "          for cf, cv in itertools.zip_longest(rf, rv, fillvalue=None):\n"
        "            if isinstance(cf, str) and cf.startswith('=') and cv is None:\n"
        "              uncached += 1\n"
        "          if ridx == 1 or (sr <= ridx < sr + mr):\n"
        "            if any(c is not None and str(c).strip() != '' for c in rv) or ridx == 1:\n"
        "              vals = [c if c is not None else '' for c in rv[:14]]\n"
        "              extra = f' ... (+{len(rv) - 14} more cols)' if len(rv) > 14 else ''\n"
        "              print(f'R{ridx}: {vals}{extra}')\n"
        "          if ridx > max(sr + mr + 5, 500):\n"
        "            break\n"
        "        if uncached:\n"
        "          print(f'NOTE: Phát hiện {uncached} ô công thức chưa có giá trị tính sẵn (data_only=True là None).')\n"
        "    wb_f.close(); wb_v.close()\n"
        "  else:\n"
        "    if '/tmp' not in sys.path: sys.path.append('/tmp')\n"
        "    import vnpt_kit\n"
        "    sheets_map = vnpt_kit.read_xlsx_sheets(target)\n"
        "    snames = list(sheets_map.keys())\n"
        "    print('SHEETS (stdlib):', ', '.join(f\"{n} ({sheets_map[n]['max_row']}r x {sheets_map[n]['max_col']}c)\" for n in snames))\n"
        "    if sh and sh not in sheets_map:\n"
        "      print(f'ERR:Không tìm thấy sheet {sh!r}. Có sẵn: {snames}')\n"
        "      sys.exit(1)\n"
        "    def _col_num(ref):\n"
        "      c = 0\n"
        "      for ch in ref:\n"
        "        if 'A' <= ch <= 'Z': c = c * 26 + (ord(ch) - 64)\n"
        "        elif 'a' <= ch <= 'z': c = c * 26 + (ord(ch) - 96)\n"
        "        else: break\n"
        "      return max(1, c)\n"
        "    def _rows_for(info):\n"
        "      by_r = {}\n"
        "      for ref, val in info['cells'].items():\n"
        "        digits = ''.join(ch for ch in ref if ch.isdigit())\n"
        "        if not digits: continue\n"
        "        r = int(digits); c = _col_num(ref)\n"
        "        by_r.setdefault(r, {})[c] = val\n"
        "      return by_r\n"
        "    if q:\n"
        "      import re as _re\n"
        "      ql = q.lower(); hits = 0\n"
        "      print(f'QUERY={q!r}:')\n"
        "      rows_all = []\n"
        "      for n in snames:\n"
        "        by_r = _rows_for(sheets_map[n])\n"
        "        for ridx in sorted(by_r):\n"
        "          if ridx > 2000: break\n"
        "          rm = by_r[ridx]; mc = max(rm)\n"
        "          txt = ' | '.join('' if rm.get(ci) is None else str(rm.get(ci)) for ci in range(1, mc + 1))\n"
        "          rows_all.append((n, ridx, txt))\n"
        "          if ql in txt.lower():\n"
        "            print(f'  [{n} R{ridx}] {txt[:220]}')\n"
        "            hits += 1\n"
        "            if hits >= 40: break\n"
        "        if hits >= 40: break\n"
        "      if hits == 0:\n"
        "        toks = list(dict.fromkeys(t for t in _re.split(r'[\\s,;:|]+', ql) if len(t) >= 2))\n"
        "        if len(toks) > 1:\n"
        "          scored = []\n"
        "          for n, ridx, txt in rows_all:\n"
        "            tl = txt.lower(); sc = sum(1 for t in toks if t in tl)\n"
        "            if sc > 0: scored.append((sc, n, ridx, txt))\n"
        "          scored.sort(key=lambda x: (-x[0], x[1], x[2]))\n"
        "          min_sc = 2 if len(toks) >= 3 and any(x[0] >= 2 for x in scored) else 1\n"
        "          print(f'MODE=MULTI_TOKEN tokens={toks[:10]}')\n"
        "          for sc, n, ridx, txt in scored:\n"
        "            if sc < min_sc: break\n"
        "            print(f'  [{n} R{ridx} +{sc}] {txt[:220]}')\n"
        "            hits += 1\n"
        "            if hits >= 40: break\n"
        "      print(f'TOTAL_HITS={hits}')\n"
        "    else:\n"
        "      target_sheets = [sh] if sh else snames[:3]\n"
        "      for n in target_sheets:\n"
        "        info = sheets_map[n]\n"
        "        by_r = _rows_for(info)\n"
        "        print(f'\\n--- Sheet: {n} (rows {sr}..{sr + mr - 1}) ---')\n"
        "        uncached = sum(1 for ref in info.get('formulas', {}) if info['cells'].get(ref) is None)\n"
        "        for ridx in sorted(by_r):\n"
        "          if ridx == 1 or (sr <= ridx < sr + mr):\n"
        "            rm = by_r[ridx]; mc = min(max(rm), 14)\n"
        "            vals = ['' if rm.get(ci) is None else rm.get(ci) for ci in range(1, mc + 1)]\n"
        "            if any(str(v).strip() != '' for v in vals) or ridx == 1:\n"
        "              extra = f' ... (+{max(rm) - 14} more cols)' if max(rm) > 14 else ''\n"
        "              print(f'R{ridx}: {vals}{extra}')\n"
        "          if ridx > max(sr + mr + 5, 500):\n"
        "            break\n"
        "        if uncached:\n"
        "          print(f'NOTE: Phát hiện {uncached} ô công thức chưa có giá trị tính sẵn (cần libreoffice/recalc_xlsx).')\n"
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
        "import sys; sys.path.insert(0, '/tmp')\n"
        "txt, used = None, 'utf-8'\n"
        "try:\n"
        "  import vnpt_kit\n"
        "  txt, used = vnpt_kit.decode_vn_bytes(raw)\n"
        "except Exception:\n"
        "  for enc in ('utf-8-sig', 'utf-8', 'cp1252', 'latin-1'):\n"
        "    try:\n"
        "      txt = raw.decode(enc, errors='strict'); used = enc; break\n"
        "    except UnicodeDecodeError:\n"
        "      continue\n"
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
        "  import re as _re\n"
        "  ql = q.lower(); hits = 0\n"
        "  print(f'DOCX TOTAL_LINES={len(lines)} QUERY={q!r}')\n"
        "  for i, ln in enumerate(lines):\n"
        "    if ql in ln.lower():\n"
        "      print(f'>{i+1}: {ln[:300]}')\n"
        "      hits += 1\n"
        "      if hits >= 40: break\n"
        "  if hits == 0:\n"
        "    toks = list(dict.fromkeys(t for t in _re.split(r'[\\s,;:|]+', ql) if len(t) >= 2))\n"
        "    if len(toks) > 1:\n"
        "      scored = [(sum(1 for t in toks if t in ln.lower()), i, ln) for i, ln in enumerate(lines)]\n"
        "      scored = [x for x in scored if x[0] > 0]\n"
        "      scored.sort(key=lambda x: (-x[0], x[1]))\n"
        "      min_sc = 2 if len(toks) >= 3 and any(x[0] >= 2 for x in scored) else 1\n"
        "      print(f'MODE=MULTI_TOKEN tokens={toks[:10]}')\n"
        "      for sc, i, ln in scored:\n"
        "        if sc < min_sc: break\n"
        "        print(f'>{i+1} (+{sc}): {ln[:300]}')\n"
        "        hits += 1\n"
        "        if hits >= 40: break\n"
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
        "import json, re\n"
        f"cfg = json.loads({cfg!r})\n"
        "p, ql, mh = cfg['path'], cfg['query'].lower(), cfg['max_hits']\n"
        "raw = open(p, 'rb').read()\n"
        "import sys; sys.path.insert(0, '/tmp')\n"
        "txt = None\n"
        "try:\n"
        "  import vnpt_kit\n"
        "  txt, _ = vnpt_kit.decode_vn_bytes(raw)\n"
        "except Exception:\n"
        "  for enc in ('utf-8-sig', 'utf-8', 'cp1252', 'latin-1'):\n"
        "    try:\n"
        "      txt = raw.decode(enc, errors='strict'); break\n"
        "    except UnicodeDecodeError:\n"
        "      continue\n"
        "if txt is None:\n"
        "  txt = raw.decode('utf-8', errors='replace')\n"
        "lines = txt.splitlines(keepends=True)\n"
        "print(f'TOTAL_LINES={len(lines)} QUERY={cfg[\"query\"]!r}')\n"
        "def _clip(line, pos, span):\n"
        "  s = line.rstrip('\\r\\n')\n"
        "  if len(s) <= 400: return s\n"
        "  a, b = max(0, pos - 180), min(len(s), pos + span + 180)\n"
        "  return ('…' if a > 0 else '') + s[a:b] + ('…' if b < len(s) else '')\n"
        "def _emit(i, pos, span, tag=''):\n"
        "  ln = lines[i]\n"
        "  if len(ln) > 400:\n"
        "    print(f'>{i+1}{tag}: {_clip(ln, pos, span)}')\n"
        "  else:\n"
        "    lo, hi = max(0, i - 1), min(len(lines), i + 2)\n"
        "    for j in range(lo, hi):\n"
        "      mark = '>' if j == i else ' '\n"
        "      s = lines[j].rstrip('\\r\\n')\n"
        "      print(f'{mark}{j+1}{tag if j == i else \"\"}: {s[:400]}')\n"
        "  print('---')\n"
        "hits = 0\n"
        "for i, ln in enumerate(lines):\n"
        "  pos = ln.lower().find(ql)\n"
        "  if pos >= 0:\n"
        "    _emit(i, pos, len(ql))\n"
        "    hits += 1\n"
        "    if hits >= mh: break\n"
        "if hits == 0:\n"
        "  toks = list(dict.fromkeys(t for t in re.split(r'[\\s,;:|]+', ql) if len(t) >= 2))\n"
        "  if len(toks) > 1:\n"
        "    scored = []\n"
        "    for i, ln in enumerate(lines):\n"
        "      ll = ln.lower(); matched = [t for t in toks if t in ll]\n"
        "      if matched: scored.append((len(matched), i, ll.find(matched[0]), len(matched[0])))\n"
        "    scored.sort(key=lambda x: (-x[0], x[1]))\n"
        "    min_sc = 2 if len(toks) >= 3 and any(x[0] >= 2 for x in scored) else 1\n"
        "    print(f'MODE=MULTI_TOKEN tokens={toks[:10]}')\n"
        "    for sc, i, pos, span in scored:\n"
        "      if sc < min_sc: break\n"
        "      _emit(i, pos, span, f' (+{sc})')\n"
        "      hits += 1\n"
        "      if hits >= mh: break\n"
        "print(f'TOTAL_HITS={hits}')\n"
    )


def build_grid_overlay_py(img_path: str, out_path: str, click_xy: tuple[int, int] | None = None) -> str:
    """Return a Python snippet that overlays a 100px coordinate grid (+ optional crosshair) on a screenshot.

    Uses PIL if available, else ImageMagick `convert`, and falls back cleanly to copying the original image.
    """
    xy = [int(click_xy[0]), int(click_xy[1])] if click_xy and len(click_xy) == 2 else None
    cfg = json.dumps({"img": img_path, "out": out_path, "xy": xy}, ensure_ascii=False)
    return (
        "import json, os, shutil, subprocess\n"
        f"cfg = json.loads({cfg!r})\n"
        "src, dst, xy = cfg['img'], cfg['out'], cfg['xy']\n"
        "def _fallback():\n"
        "  if os.path.abspath(src) != os.path.abspath(dst) and os.path.isfile(src):\n"
        "    shutil.copyfile(src, dst)\n"
        "  print('GRID=FALLBACK')\n"
        "if not os.path.isfile(src):\n"
        "  print('GRID=MISSING'); raise SystemExit(0)\n"
        "done = False\n"
        "try:\n"
        "  from PIL import Image, ImageDraw\n"
        "  im = Image.open(src).convert('RGBA')\n"
        "  w, h = im.size\n"
        "  ov = Image.new('RGBA', (w, h), (0, 0, 0, 0))\n"
        "  dr = ImageDraw.Draw(ov)\n"
        "  for x in range(100, w, 100):\n"
        "    dr.line([(x, 0), (x, h)], fill=(0, 120, 255, 85), width=1)\n"
        "    dr.rectangle([x + 2, 2, x + 36, 15], fill=(0, 0, 0, 150))\n"
        "    dr.text((x + 4, 3), str(x), fill=(255, 255, 0, 235))\n"
        "  for y in range(100, h, 100):\n"
        "    dr.line([(0, y), (w, y)], fill=(0, 120, 255, 85), width=1)\n"
        "    dr.rectangle([2, y + 2, 36, y + 15], fill=(0, 0, 0, 150))\n"
        "    dr.text((4, y + 3), str(y), fill=(255, 255, 0, 235))\n"
        "  if xy:\n"
        "    cx, cy = xy\n"
        "    dr.line([(cx - 16, cy), (cx + 16, cy)], fill=(255, 0, 0, 240), width=2)\n"
        "    dr.line([(cx, cy - 16), (cx, cy + 16)], fill=(255, 0, 0, 240), width=2)\n"
        "    dr.ellipse([cx - 5, cy - 5, cx + 5, cy + 5], outline=(255, 0, 0, 240), width=2)\n"
        "  out_im = Image.alpha_composite(im, ov).convert('RGB')\n"
        "  out_im.save(dst)\n"
        "  print(f'GRID=OK METHOD=PIL SIZE={w}x{h}')\n"
        "  done = True\n"
        "except Exception:\n"
        "  pass\n"
        "if not done and shutil.which('convert') and shutil.which('identify'):\n"
        "  try:\n"
        "    dim = subprocess.run(['identify', '-format', '%w %h', src], capture_output=True, text=True, timeout=5)\n"
        "    parts = (dim.stdout or '').strip().split()\n"
        "    if len(parts) == 2:\n"
        "      w, h = int(parts[0]), int(parts[1])\n"
        "      cmd = ['convert', src, '-stroke', 'rgba(0,120,255,0.40)', '-strokewidth', '1']\n"
        "      for x in range(100, w, 100):\n"
        "        cmd += ['-draw', f'line {x},0 {x},{h}']\n"
        "      for y in range(100, h, 100):\n"
        "        cmd += ['-draw', f'line 0,{y} {w},{y}']\n"
        "      cmd += ['-stroke', 'none', '-fill', 'yellow', '-pointsize', '12']\n"
        "      for x in range(100, w, 100):\n"
        "        cmd += ['-undercolor', 'rgba(0,0,0,0.6)', '-annotate', f'+{x+2}+12', str(x)]\n"
        "      for y in range(100, h, 100):\n"
        "        cmd += ['-undercolor', 'rgba(0,0,0,0.6)', '-annotate', f'+2+{y+12}', str(y)]\n"
        "      if xy:\n"
        "        cx, cy = xy\n"
        "        cmd += ['-undercolor', 'none', '-stroke', 'red', '-strokewidth', '2', '-fill', 'none',\n"
        "                '-draw', f'line {cx-16},{cy} {cx+16},{cy}', '-draw', f'line {cx},{cy-16} {cx},{cy+16}',\n"
        "                '-draw', f'circle {cx},{cy} {cx+5},{cy}']\n"
        "      cmd.append(dst)\n"
        "      r = subprocess.run(cmd, capture_output=True, text=True, timeout=10)\n"
        "      if r.returncode == 0 and os.path.isfile(dst):\n"
        "        print(f'GRID=OK METHOD=IMAGEMAGICK SIZE={w}x{h}')\n"
        "        done = True\n"
        "  except Exception:\n"
        "    pass\n"
        "if not done:\n"
        "  _fallback()\n"
    )
