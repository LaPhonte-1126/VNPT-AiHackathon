"""Container environment probing, schema preview, and small parsing helpers."""
from __future__ import annotations

import ast
import re
from typing import Any

ENV_PROBE_CMD = (
    "ls -la /app && ls -la /app/files 2>/dev/null || true; "
    "echo '___VNPT_ENV___'; "
    "python3 - <<'EOF'\n"
    "import collections, glob, importlib.util, json, os, shutil, socket, subprocess, time, zipfile, xml.etree.ElementTree as ET\n"
    "cmds = [c for c in ('tesseract','pdftotext','pdftoppm','libreoffice','convert','xdotool','jq') if shutil.which(c)]\n"
    "no_cmds = [c for c in ('tesseract','pdftotext','pdftoppm','libreoffice','convert','xdotool','jq') if not shutil.which(c)]\n"
    "pkgs = [p for p in ('openpyxl','PIL','pypdf','pandas','requests','fitz','bs4','lxml','httpx','aiohttp','pdfplumber','docx','yaml','numpy','scipy','cv2','pytesseract') if importlib.util.find_spec(p)]\n"
    "no_pkgs = [p for p in ('openpyxl','PIL','pypdf','pandas','requests','fitz','bs4','lxml','httpx','aiohttp','pdfplumber','docx','yaml','numpy','scipy','cv2','pytesseract') if not importlib.util.find_spec(p)]\n"
    "surf = []\n"
    "if os.path.exists('/app/.session'): surf.append('session=/app/.session')\n"
    "if os.path.exists('/app/.gui_token'): surf.append('gui_api=/app/.gui_token')\n"
    "disp = (os.environ.get('DISPLAY') or '').strip()\n"
    "def _x11_alive(d):\n"
    "  if not d or not shutil.which('xdotool'): return False\n"
    "  m = d.split(':')[-1].split('.')[0]\n"
    "  sp = f'/tmp/.X11-unix/X{m}'\n"
    "  if not os.path.exists(sp): return False\n"
    "  try:\n"
    "    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)\n"
    "    s.settimeout(0.5); s.connect(sp); s.close(); return True\n"
    "  except OSError: return False\n"
    "if disp and not _x11_alive(disp): disp = ''\n"
    "if not disp:\n"
    "  if _x11_alive(':99'): disp = ':99'\n"
    "  else:\n"
    "    for xp in sorted(glob.glob('/tmp/.X11-unix/X*')):\n"
    "      num = os.path.basename(xp).lstrip('X')\n"
    "      if num.isdigit() and _x11_alive(':' + num):\n"
    "        disp = ':' + num; break\n"
    "if disp: surf.append('x11=' + disp)\n"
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
    "        if h not in ('localhost','ip6-localhost','ip6-loopback','ip6-allnodes','ip6-allrouters') and not h.startswith('ip6-') and not (len(h) >= 12 and all(c in '0123456789abcdef' for c in h.lower())):\n"
    "          if h not in hosts: hosts.append(h)\n"
    "except OSError: pass\n"
    "print('HOSTS=' + ','.join(hosts[:12] or ['none']))\n"
    "afiles = []\n"
    "for dp, dns, fns in os.walk('/app'):\n"
    "  dns[:] = [d for d in sorted(dns) if not d.startswith('.') and d != 'output' and d != '__pycache__']\n"
    "  rel_depth = dp.count(os.sep) - '/app'.count(os.sep)\n"
    "  if rel_depth >= 4: dns[:] = []\n"
    "  for fn in sorted(fns):\n"
    "    if fn.startswith('.'): continue\n"
    "    afiles.append(os.path.join(dp, fn))\n"
    "    if len(afiles) >= 60: break\n"
    "  if len(afiles) >= 60: break\n"
    "print('APP_FILES=' + '|'.join(afiles))\n"
    "img_exts = ('.png', '.jpg', '.jpeg', '.webp')\n"
    "img_files = [p for p in afiles if p.lower().endswith(img_exts)]\n"
    "print(f'IMG_COUNT={len(img_files)}')\n"
    "def _cln(s, n=180):\n"
    "  t = ' '.join((s or '').replace('||', '|').split())\n"
    "  return t[:n]\n"
    "schemas, t_start = [], time.monotonic()\n"
    "for fp in afiles:\n"
    "  if len(schemas) >= 16 or (time.monotonic() - t_start) > 4.5: break\n"
    "  fl = fp.lower()\n"
    "  try:\n"
    "    sz_kb = max(1, (os.path.getsize(fp) + 1023) // 1024)\n"
    "    if fl.endswith('.xlsx') and zipfile.is_zipfile(fp):\n"
    "      with zipfile.ZipFile(fp) as zf:\n"
    "        znames = set(zf.namelist())\n"
    "        if 'xl/workbook.xml' in znames:\n"
    "          root = ET.fromstring(zf.read('xl/workbook.xml'))\n"
    "          ns_r = '{http://schemas.openxmlformats.org/officeDocument/2006/relationships}'\n"
    "          sh_els = [el for el in root.iter() if el.tag.endswith('}sheet') and el.attrib.get('name')]\n"
    "          names = [el.attrib.get('name','') for el in sh_els]\n"
    "          rcnt = ''\n"
    "          if sh_els:\n"
    "            rels = {}\n"
    "            if 'xl/_rels/workbook.xml.rels' in znames:\n"
    "              rr = ET.fromstring(zf.read('xl/_rels/workbook.xml.rels'))\n"
    "              for rel in rr:\n"
    "                tgt = rel.attrib.get('Target','').lstrip('/')\n"
    "                if tgt and not tgt.startswith('xl/'): tgt = 'xl/' + tgt\n"
    "                rels[rel.attrib.get('Id','')] = tgt\n"
    "            first_tgt = rels.get(sh_els[0].attrib.get(f'{ns_r}id',''), 'xl/worksheets/sheet1.xml')\n"
    "            if first_tgt in znames:\n"
    "              raw_ws = zf.read(first_tgt)\n"
    "              rcnt = f', r1={raw_ws.count(b\"<row\")}'\n"
    "          if names: schemas.append(f'{fp} ({sz_kb}KB): sheets=' + _cln(','.join(names[:10]), 160) + rcnt)\n"
    "    elif fl.endswith(('.csv', '.tsv')):\n"
    "      with open(fp, 'r', encoding='utf-8-sig', errors='replace') as f:\n"
    "        hdr = _cln(f.readline(), 120)\n"
    "        smp = _cln(f.readline(), 120)\n"
    "        cnt = (1 if hdr else 0) + (1 if smp else 0)\n"
    "        for _ in f:\n"
    "          cnt += 1\n"
    "          if cnt > 20000: break\n"
    "      cstr = f'{cnt}+' if cnt > 20000 else str(cnt)\n"
    "      schemas.append(f'{fp} ({sz_kb}KB): ~{cstr}L, hdr={hdr}' + (f', sample={smp}' if smp else ''))\n"
    "    elif fl.endswith('.json') and os.path.getsize(fp) <= 524288:\n"
    "      data = json.load(open(fp, encoding='utf-8-sig', errors='replace'))\n"
    "      if isinstance(data, list):\n"
    "        kstr = (', item_keys=' + ','.join(str(k) for k in list(data[0].keys())[:10])) if data and isinstance(data[0], dict) else ''\n"
    "        schemas.append(f'{fp} ({sz_kb}KB): json list[{len(data)}]{_cln(kstr, 160)}')\n"
    "      elif isinstance(data, dict):\n"
    "        schemas.append(f'{fp} ({sz_kb}KB): json dict keys=' + _cln(','.join(str(k) for k in list(data.keys())[:10]), 160))\n"
    "    elif fl.endswith('.xml') and os.path.getsize(fp) <= 524288:\n"
    "      root = ET.parse(fp).getroot()\n"
    "      rtag = root.tag.split('}', 1)[-1]\n"
    "      cc = collections.Counter(ch.tag.split('}', 1)[-1] for ch in root)\n"
    "      cstr = ','.join(f'{k}:{v}' for k, v in cc.most_common(8))\n"
    "      schemas.append(f'{fp} ({sz_kb}KB): xml root={rtag}' + (f' children={cstr}' if cstr else ''))\n"
    "    elif fl.endswith('.docx') and zipfile.is_zipfile(fp):\n"
    "      with zipfile.ZipFile(fp) as zf:\n"
    "        if 'word/document.xml' in zf.namelist():\n"
    "          root = ET.fromstring(zf.read('word/document.xml'))\n"
    "          ns_w = '{http://schemas.openxmlformats.org/wordprocessingml/2006/main}'\n"
    "          txt = ' '.join(''.join(x.text or '' for x in p.iter(f'{ns_w}t')).strip() for p in root.iter(f'{ns_w}p'))\n"
    "          txt = _cln(txt, 250000)\n"
    "          schemas.append(f'{fp} ({sz_kb}KB): docx {len(txt)}c, prev={txt[:250]}')\n"
    "    elif fl.endswith('.pdf') and shutil.which('pdfinfo'):\n"
    "      r = subprocess.run(['pdfinfo', fp], capture_output=True, text=True, timeout=2)\n"
    "      pg = '?'\n"
    "      for ln in (r.stdout or '').splitlines():\n"
    "        if ln.startswith('Pages:'):\n"
    "          pg = ln.split(':', 1)[1].strip(); break\n"
    "      note = ''\n"
    "      if shutil.which('pdftotext') and (time.monotonic() - t_start) < 3.8:\n"
    "        t1 = subprocess.run(['pdftotext', '-f', '1', '-l', '1', fp, '-'], capture_output=True, text=True, timeout=2)\n"
    "        stxt = (t1.stdout or '').strip()\n"
    "        note = ' SCANNED' if len(stxt) < 40 else (', prev=' + _cln(stxt, 120))\n"
    "      schemas.append(f'{fp} ({sz_kb}KB): pdf {pg}p{note}')\n"
    "    elif fl.endswith(img_exts):\n"
    "      schemas.append(f'{fp}: img {sz_kb}KB')\n"
    "  except Exception: pass\n"
    "if schemas: print('FILE_SCHEMA=' + ' || '.join(_cln(s, 360) for s in schemas))\n"
    "try:\n"
    "  import re as _re, urllib.parse as _up, urllib.request as _ur\n"
    "  _ck = open('/app/.session', encoding='utf-8', errors='replace').read().strip() if os.path.exists('/app/.session') else ''\n"
    "  _hdr = {'Cookie': _ck} if _ck else {}\n"
    "  _api_re = _re.compile(r'/(?:api|v\\d)/[A-Za-z0-9_./:-]+')\n"
    "  _scr_re = _re.compile(r'<script[^>]+src=[\"\\']([^\"\\']+\\.js(?:\\?[^\"\\']*)?)[\"\\']', _re.I)\n"
    "  _amap, _t_api = [], time.monotonic()\n"
    "  for _h in [h for h in hosts if 'gui' not in h.lower()][:4]:\n"
    "    if (time.monotonic() - _t_api) > 3.5: break\n"
    "    for _port in (8080, 80, 8000, 3000, 5000):\n"
    "      if (time.monotonic() - _t_api) > 3.5: break\n"
    "      _base = f'http://{_h}:{_port}' if _port != 80 else f'http://{_h}'\n"
    "      try:\n"
    "        with _ur.urlopen(_ur.Request(_base + '/', headers=_hdr), timeout=2) as _r:\n"
    "          if _r.status >= 400: continue\n"
    "          _html = _r.read(200000).decode('utf-8', 'replace')\n"
    "        _eps = []\n"
    "        _seen_ep = set()\n"
    "        def _add_eps(_txt):\n"
    "          for _m in _api_re.findall(_txt):\n"
    "            _ep = _m.rstrip('.:-/')\n"
    "            if _ep and _ep not in _seen_ep and len(_eps) < 30:\n"
    "              _seen_ep.add(_ep); _eps.append(_ep)\n"
    "        _add_eps(_html)\n"
    "        _origin = _up.urlsplit(_base).netloc\n"
    "        _js_urls = []\n"
    "        for _src in _scr_re.findall(_html):\n"
    "          _ju = _up.urljoin(_base + '/', _src)\n"
    "          if _up.urlsplit(_ju).netloc == _origin and _ju not in _js_urls:\n"
    "            _js_urls.append(_ju)\n"
    "          if len(_js_urls) >= 2: break\n"
    "        for _ju in _js_urls:\n"
    "          if (time.monotonic() - _t_api) > 3.5: break\n"
    "          try:\n"
    "            with _ur.urlopen(_ur.Request(_ju, headers=_hdr), timeout=2) as _r2:\n"
    "              _raw = _r2.read(300001)\n"
    "            if len(_raw) <= 300000:\n"
    "              _add_eps(_raw.decode('utf-8', 'replace'))\n"
    "          except Exception: pass\n"
    "        if _eps:\n"
    "          _amap.append(f'{_base}: ' + ', '.join(_eps))\n"
    "          break\n"
    "      except Exception: continue\n"
    "  if _amap: print('API_MAP=' + ' || '.join(_amap))\n"
    "except Exception: pass\n"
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


def extract_probe_images(raw: str) -> list[str]:
    """Return image file paths in /app discovered by ENV_PROBE_CMD (useful for batch extract_vision)."""
    exts = (".png", ".jpg", ".jpeg", ".webp")
    return [p for p in _extract_probe_files(raw) if p.lower().endswith(exts)]


_API_ROUTE_RE = re.compile(r"/(?:api|v\d)/[A-Za-z0-9_./:-]+")
_SCRIPT_SRC_RE = re.compile(r"<script[^>]+src=[\"']([^\"']+\.js(?:\?[^\"']*)?)[\"']", re.IGNORECASE)


def extract_js_script_urls(html: str, base_url: str, *, max_scripts: int = 2) -> list[str]:
    """Extract up to `max_scripts` same-origin `.js` script URLs from HTML."""
    import urllib.parse

    base_norm = base_url if base_url.endswith("/") else base_url + "/"
    origin = urllib.parse.urlsplit(base_norm).netloc
    urls: list[str] = []
    for src in _SCRIPT_SRC_RE.findall(html or ""):
        full = urllib.parse.urljoin(base_norm, src)
        if urllib.parse.urlsplit(full).netloc == origin and full not in urls:
            urls.append(full)
        if len(urls) >= max_scripts:
            break
    return urls


def extract_api_routes_from_text(text: str, *, max_routes: int = 30) -> list[str]:
    """Extract deduplicated `/(api|vN)/...` route paths from HTML or JS bundle text."""
    seen: set[str] = set()
    routes: list[str] = []
    for match in _API_ROUTE_RE.findall(text or ""):
        ep = match.rstrip(".:-/")
        if ep and ep not in seen:
            seen.add(ep)
            routes.append(ep)
            if len(routes) >= max_routes:
                break
    return routes


def _extract_probe_api_map(raw: str) -> str:
    """Extract compact JS/HTML API route summary from ENV_PROBE_CMD output."""
    if "___VNPT_ENV___" not in raw:
        return ""
    _, probe_part = raw.split("___VNPT_ENV___", 1)
    for line in probe_part.splitlines():
        if line.startswith("API_MAP="):
            val = line.split("=", 1)[1].strip()
            if val:
                return "\n".join(s.strip() for s in val.split("||") if s.strip())
    return ""


def extract_probe_dossier(raw: str) -> dict[str, Any]:
    """Parse structured preflight dossier from ENV_PROBE_CMD output."""
    probed, has_gui_api, has_x11 = _extract_probe_surfaces(raw)
    files = _extract_probe_files(raw)
    images = [p for p in files if p.lower().endswith((".png", ".jpg", ".jpeg", ".webp"))]
    x11_display = ""
    img_count = len(images)
    kv: dict[str, str] = {}
    if "___VNPT_ENV___" in raw:
        _, probe_part = raw.split("___VNPT_ENV___", 1)
        for line in probe_part.splitlines():
            if "=" in line:
                k, v = line.split("=", 1)
                kv[k.strip()] = v.strip()
            if line.startswith("SURF="):
                m = re.search(r"x11=([^,\s]+)", line)
                if m:
                    x11_display = m.group(1)
            elif line.startswith("IMG_COUNT="):
                try:
                    img_count = int(line.split("=", 1)[1].strip())
                except ValueError:
                    pass
    return {
        "probed": probed,
        "has_gui_api": has_gui_api,
        "has_x11": has_x11,
        "x11_display": x11_display,
        "hosts": _extract_probe_hosts(raw),
        "files": files,
        "images": images,
        "img_count": img_count,
        "missing_packages": [p.strip() for p in kv.get("PKG_NO", "").split(",") if p.strip() and p.strip() != "none"],
        "schema": _extract_probe_schema(raw),
        "api_map": _extract_probe_api_map(raw),
    }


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
    api_map = kv.get("API_MAP", "")
    img_count = _safe_int(kv.get("IMG_COUNT"), 0)
    intro = (
        f"Môi trường có sẵn: công cụ=[{cli_ok}] | gói Python=[{pkg_ok}] | bề mặt=[{surf}]"
        + (f" | hosts=[{hosts}]" if hosts and hosts != "none" else "")
        + (f" | ảnh=[{img_count}]" if img_count > 0 else "")
        + (f" | api_map=[{api_map}]" if api_map else "")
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
