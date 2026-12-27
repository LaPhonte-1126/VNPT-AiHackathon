"""Reusable in-container toolkit and resource-aware helpers for VNPT harness."""
from __future__ import annotations

from pathlib import Path

# Uploaded once per container to /tmp/vnpt_kit.py (0 LLM tokens).
# Pure Python stdlib (openpyxl optional) so it runs in every d1..d6 container.
VNPT_KIT_PY = r'''"""Lightweight helper toolkit for VNPT Track 2 tasks (auto-installed at /tmp/vnpt_kit.py)."""
from __future__ import annotations

import atexit
import csv
import glob
import datetime as _dt
import hashlib
import http.cookiejar
import io
import itertools
import json
import math
import os
import posixpath
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
import zipfile
from html.parser import HTMLParser
from typing import Any

LAST_RECALC_ERRORS: list[str] = []
MUTATION_LOG_PATH = "/tmp/work/writes.jsonl"
_ACTIVE_PLAN_CTX = {"plan_key": "", "item_id": ""}
_PLAN_WORK_DIR = "/tmp/work"
_MUTATION_LOG_LOCK = threading.Lock()
_XLSX_ERR_TOKENS = ("#REF!", "#DIV/0!", "#VALUE!", "#NAME?", "#N/A", "#NUM!", "#SPILL!", "#CALC!", "#NULL!")
_CELL_REF_RE = re.compile(r"[A-Za-z]+[1-9]\d*")


def ocr_index(path: str = "/tmp/work/ocr/index.json") -> dict[str, Any]:
    """Return OCR provenance metadata, or empty maps when the index is unavailable."""
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError, TypeError):
        return {"by_source": {}, "by_ocr_path": {}}
    if not isinstance(data, dict):
        return {"by_source": {}, "by_ocr_path": {}}
    by_source = data.get("by_source")
    by_ocr_path = data.get("by_ocr_path")
    return {
        "by_source": by_source if isinstance(by_source, dict) else {},
        "by_ocr_path": by_ocr_path if isinstance(by_ocr_path, dict) else {},
    }


def read_pdf(path: str, page_start: int | None = None, page_end: int | None = None, timeout: int = 20) -> str:
    """Extract layout-preserving text from a PDF via pdftotext with disk caching (no pypdf/fitz needed)."""
    abs_p = os.path.abspath(path)
    cache_path = ""
    try:
        st = os.stat(abs_p)
        sig = f"{abs_p}|{st.st_size}|{st.st_mtime_ns}|{page_start}|{page_end}"
        cache_dir = "/tmp/work/cache"
        cache_path = os.path.join(cache_dir, f"pdf_{hashlib.sha1(sig.encode('utf-8', 'ignore')).hexdigest()[:14]}.txt")
        if os.path.isfile(cache_path):
            with open(cache_path, "r", encoding="utf-8", errors="replace") as f:
                return f.read()
    except OSError:
        cache_path = ""
    cmd = ["pdftotext", "-layout"]
    if page_start is not None:
        cmd += ["-f", str(int(page_start))]
    if page_end is not None:
        cmd += ["-l", str(int(page_end))]
    cmd += [path, "-"]
    try:
        res = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"[PDF_TIMEOUT] pdftotext timed out after {timeout}s on {path}") from exc
    if res.returncode != 0:
        raise RuntimeError(f"pdftotext rc={res.returncode}: {(res.stderr or res.stdout)[:400]}")
    out = res.stdout if (res.stdout or "").strip() else "[SCANNED_OR_EMPTY_PDF: hãy dùng extract_vision]"
    if cache_path:
        try:
            os.makedirs(os.path.dirname(cache_path), exist_ok=True)
            with open(cache_path, "w", encoding="utf-8") as f:
                f.write(out)
        except OSError:
            pass
    return out


def _docx_elem_text(el: ET.Element, ns: str) -> str:
    parts: list[str] = []
    for node in el.iter():
        if node.tag == f"{ns}t":
            if node.text:
                parts.append(node.text)
        elif node.tag == f"{ns}tab":
            parts.append("\t")
        elif node.tag in (f"{ns}br", f"{ns}cr"):
            parts.append("\n")
    return "".join(parts)


def _docx_extract_xml_lines(raw: bytes, ns: str) -> list[str]:
    lines: list[str] = []
    root = ET.fromstring(raw)
    container = root.find(f"{ns}body")
    if container is None:
        container = root
    for child in container:
        tag = child.tag
        if tag == f"{ns}p":
            txt = _docx_elem_text(child, ns).strip()
            if txt:
                lines.append(txt)
        elif tag == f"{ns}tbl":
            for tr in child.findall(f"{ns}tr"):
                cells = []
                for tc in tr.findall(f"{ns}tc"):
                    ctxt = " ".join(
                        _docx_elem_text(p, ns).strip()
                        for p in tc.findall(f"{ns}p")
                    ).strip()
                    cells.append(ctxt)
                if any(cells):
                    lines.append(" | ".join(cells))
    return lines


def read_docx(path: str) -> list[str]:
    """Read headers, paragraphs, tables, and footers from a .docx file using Python stdlib only."""
    lines: list[str] = []
    ns = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
    with zipfile.ZipFile(path, "r") as zf:
        names = zf.namelist()
        headers = sorted(n for n in names if re.fullmatch(r"word/header\d*\.xml", n))
        footers = sorted(n for n in names if re.fullmatch(r"word/footer\d*\.xml", n))
        for part in headers:
            lines.extend(_docx_extract_xml_lines(zf.read(part), ns))
        if "word/document.xml" in names:
            lines.extend(_docx_extract_xml_lines(zf.read("word/document.xml"), ns))
        for part in footers:
            lines.extend(_docx_extract_xml_lines(zf.read(part), ns))
    return lines


def _convert_xls_to_xlsx(path: str, timeout: int = 25) -> tuple[str, str]:
    """Convert legacy .xls to a temporary .xlsx via LibreOffice. Returns (xlsx_path, tmp_dir)."""
    prof_dir = tempfile.mkdtemp(prefix="lo_xls_prof_")
    tmp_dir = tempfile.mkdtemp(prefix="lo_xls_")
    stderr_snip = ""
    try:
        res = subprocess.run(
            [
                "libreoffice",
                "--headless",
                f"-env:UserInstallation=file://{prof_dir}",
                "--convert-to",
                "xlsx",
                "--outdir",
                tmp_dir,
                path,
            ],
            check=False,
            timeout=timeout,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        stderr_snip = (res.stderr or "").strip()[:300]
    except (subprocess.TimeoutExpired, FileNotFoundError) as e:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        raise RuntimeError(f"Cannot convert .xls via LibreOffice: {e}") from e
    finally:
        shutil.rmtree(prof_dir, ignore_errors=True)
    base = os.path.splitext(os.path.basename(path))[0] + ".xlsx"
    out_p = os.path.join(tmp_dir, base)
    if not os.path.isfile(out_p) or os.path.getsize(out_p) == 0:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        detail = f" ({stderr_snip})" if stderr_snip else ""
        raise RuntimeError(f"LibreOffice did not produce converted .xlsx for {path}{detail}")
    return out_p, tmp_dir


def read_xml(path: str, max_items: int | None = 200) -> list[dict[str, Any]]:
    """Parse XML into flat list of dicts (preserving attributes, mixed text/tail, and truncation notice)."""
    root = ET.parse(path).getroot()

    def _strip_ns(tag: str) -> str:
        return tag.split("}", 1)[1] if "}" in tag else tag

    def _flatten(el: Any) -> dict[str, Any]:
        row: dict[str, Any] = {}
        for k, v in el.attrib.items():
            row[f"@{_strip_ns(k)}"] = v
        children = list(el)
        if not children:
            txt = (el.text or "").strip()
            if txt:
                row[_strip_ns(el.tag)] = txt
            return row
        text_parts: list[str] = []
        lead = (el.text or "").strip()
        if lead:
            text_parts.append(lead)
        for ch in children:
            key = _strip_ns(ch.tag)
            sub_children = list(ch)
            if sub_children:
                val: Any = _flatten(ch)
            else:
                val = (ch.text or "").strip()
                if ch.attrib:
                    d_ch: dict[str, Any] = {f"@{_strip_ns(ak)}": av for ak, av in ch.attrib.items()}
                    if val:
                        d_ch[key] = val
                    val = d_ch
            if key in row:
                if not isinstance(row[key], list):
                    row[key] = [row[key]]
                row[key].append(val)
            else:
                row[key] = val
            tail = (ch.tail or "").strip()
            if tail:
                text_parts.append(tail)
        if text_parts:
            row["#text"] = " ".join(text_parts)
        return row

    children = list(root)
    if not children:
        return [_flatten(root)]
    truncated = max_items is not None and len(children) > max_items
    selected = children if max_items is None else children[:max_items]
    items = [_flatten(ch) for ch in selected]
    if truncated:
        items.append({
            "_truncated": True,
            "_returned": len(selected),
            "_total": len(children),
            "_note": f"Truncated at max_items={max_items}; pass max_items=None for all {len(children)} items.",
        })
    return items


def read_json(path: str) -> Any:
    """Read UTF-8-SIG / UTF-8 JSON file strictly before falling back to replacement decode."""
    for enc in ("utf-8-sig", "utf-8"):
        try:
            with open(path, "r", encoding=enc, errors="strict") as f:
                return json.load(f)
        except UnicodeDecodeError:
            continue
    with open(path, "r", encoding="utf-8", errors="replace") as f:
        return json.load(f)


def _is_empty_json_value(val: Any) -> bool:
    """True when a parsed JSON value is structurally empty (None, '', [], {}, or nested empties).

    Numeric 0 and boolean False are valid populated values and are NOT treated as empty.
    """
    if val is None or val == "" or val == [] or val == {}:
        return True
    if isinstance(val, list):
        return all(_is_empty_json_value(x) for x in val)
    if isinstance(val, dict):
        if not val:
            return True
        return all(_is_empty_json_value(v) for v in val.values())
    return False


def _backup_if_regressed_json(path: str, new_data: Any) -> str | None:
    """Back up an existing populated JSON file if overwritten by an empty JSON structure."""
    if not os.path.isfile(path) or not _is_empty_json_value(new_data):
        return None
    try:
        raw = open(path, "rb").read()
        if not raw or len(raw) > 262_144:
            return None
        old_obj = json.loads(raw.decode("utf-8", errors="replace"))
        if _is_empty_json_value(old_obj):
            return None
        bdir = "/tmp/work/cache"
        os.makedirs(bdir, exist_ok=True)
        bak = os.path.join(bdir, f"prev_{os.path.basename(path)}.bak")
        with open(bak, "wb") as bf:
            bf.write(raw)
        return bak
    except Exception:
        return None


def _snap_out(out_dir: str = "/app/output", snap_path: str = "/tmp/work/cache/.out_snap.json") -> None:
    """Internal: snapshot populated /app/output/*.json files before exec_python runs."""
    try:
        if not os.path.isdir(out_dir):
            return
        snap: dict[str, list[Any]] = {}
        for fn in sorted(os.listdir(out_dir)):
            if not fn.lower().endswith(".json"):
                continue
            p = os.path.join(out_dir, fn)
            if not os.path.isfile(p):
                continue
            sz = os.path.getsize(p)
            if sz <= 0 or sz > 65_536:
                continue
            raw = open(p, "rb").read()
            obj = json.loads(raw.decode("utf-8", errors="replace"))
            if not _is_empty_json_value(obj):
                snap[p] = [sz, raw.decode("utf-8", errors="replace")]
        os.makedirs(os.path.dirname(snap_path), exist_ok=True)
        with open(snap_path, "w", encoding="utf-8") as sf:
            json.dump(snap, sf, ensure_ascii=False)
    except Exception:
        pass


def _check_out(snap_path: str = "/tmp/work/cache/.out_snap.json", bak_dir: str = "/tmp/work/cache") -> None:
    """Internal: emit REGRESS=... lines if populated /app/output/*.json got overwritten with empty JSON."""
    try:
        if not os.path.isfile(snap_path):
            return
        snap = json.loads(open(snap_path, "r", encoding="utf-8").read())
        os.unlink(snap_path)
        for p, info in snap.items():
            old_sz, old_txt = int(info[0]), str(info[1])
            os.makedirs(bak_dir, exist_ok=True)
            bak = os.path.join(bak_dir, f"prev_{os.path.basename(p)}.bak")
            if not os.path.isfile(p):
                with open(bak, "w", encoding="utf-8") as bf:
                    bf.write(old_txt)
                print(f"REGRESS={p}|{old_sz}|0|{bak}")
                continue
            raw = open(p, "rb").read()
            new_sz = len(raw)
            try:
                new_obj = json.loads(raw.decode("utf-8", errors="replace"))
                regressed = _is_empty_json_value(new_obj)
            except ValueError:
                regressed = new_sz < 10
            if regressed:
                with open(bak, "w", encoding="utf-8") as bf:
                    bf.write(old_txt)
                print(f"REGRESS={p}|{old_sz}|{new_sz}|{bak}")
    except Exception:
        pass


def write_json(path: str, data: Any, indent: int = 2) -> str:
    """Write UTF-8 JSON (ensure_ascii=False, creates parent dirs, backs up populated file if overwritten with empty)."""
    os.makedirs(os.path.dirname(os.path.abspath(path)) or ".", exist_ok=True)
    bak = _backup_if_regressed_json(path, data)
    if bak:
        sys.stderr.write(
            f"[WARN] Overwriting populated {path} with empty JSON; previous copy saved at {bak}\n"
        )
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=indent)
    return path


def search_files(
    root: str = "/app",
    contains: str | None = None,
    exts: tuple[str, ...] | list[str] | None = None,
    max_hits: int = 40,
) -> list[dict[str, Any]]:
    """Fast stdlib search across nested directories (txt/csv/json/xml/docx/pdf)."""
    needle = (contains or "").strip().lower()
    ext_set = {e.lower() if e.startswith(".") else "." + e.lower() for e in (exts or ())}
    hits: list[dict[str, Any]] = []
    skip_dirs = {".git", "__pycache__", "node_modules"}
    for dp, dns, fns in os.walk(root):
        dns[:] = [d for d in sorted(dns) if d not in skip_dirs and not d.startswith(".")]
        for fn in sorted(fns):
            if fn.startswith("."):
                continue
            p = os.path.join(dp, fn)
            ext = os.path.splitext(fn)[1].lower()
            if ext_set and ext not in ext_set:
                continue
            if not needle:
                hits.append({"path": p, "match": ""})
            else:
                try:
                    txt = ""
                    if ext == ".docx":
                        txt = "\n".join(read_docx(p))
                    elif ext == ".pdf":
                        txt = read_pdf(p, page_start=1, page_end=10, timeout=8)
                    elif ext in (".txt", ".md", ".csv", ".tsv", ".json", ".xml", ".html", ".log", ".py", ".ini", ".yaml", ".yml"):
                        if os.path.getsize(p) <= 2_000_000:
                            with open(p, "r", encoding="utf-8-sig", errors="replace") as f:
                                txt = f.read()
                    if txt and needle in txt.lower():
                        idx = txt.lower().find(needle)
                        snip = txt[max(0, idx - 60): idx + 120].replace("\n", " ").strip()
                        hits.append({"path": p, "match": snip})
                except Exception:
                    continue
            if len(hits) >= max_hits:
                return hits
    return hits


def write_csv(
    path: str,
    rows: list[dict[str, Any]] | list[list[Any]],
    fieldnames: list[str] | None = None,
    delimiter: str = ",",
) -> str:
    """Write CSV cleanly (UTF-8 no BOM, no trailing blank rows)."""
    os.makedirs(os.path.dirname(os.path.abspath(path)) or ".", exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="") as f:
        if rows and isinstance(rows[0], dict):
            cols = fieldnames or list(rows[0].keys())
            w = csv.DictWriter(f, fieldnames=cols, delimiter=delimiter, extrasaction="ignore")
            w.writeheader()
            for r in rows:
                if any(r.get(c) is not None and str(r.get(c)).strip() != "" for c in cols):
                    w.writerow(r)
        else:
            w2 = csv.writer(f, delimiter=delimiter)
            if fieldnames:
                w2.writerow(fieldnames)
            for r in rows:
                if any(v is not None and str(v).strip() != "" for v in r):
                    w2.writerow(r)
    return path


def _col_idx(cell_ref: str) -> int:
    col = 0
    for ch in cell_ref:
        if "A" <= ch <= "Z":
            col = col * 26 + (ord(ch) - 64)
        elif "a" <= ch <= "z":
            col = col * 26 + (ord(ch) - 96)
        else:
            break
    return max(0, col - 1)


def _resolve_xlsx_target(target: str) -> str:
    t = (target or "").replace("\\", "/")
    if t.startswith("/"):
        return posixpath.normpath(t.lstrip("/"))
    if t.startswith("xl/"):
        return posixpath.normpath(t)
    return posixpath.normpath(posixpath.join("xl", t))


def _load_xlsx_rels_and_sheets(zf: zipfile.ZipFile, names: set[str], ns_m: str, ns_r: str) -> list[tuple[str, str]]:
    rels_map: dict[str, str] = {}
    if "xl/_rels/workbook.xml.rels" in names:
        rr = ET.fromstring(zf.read("xl/_rels/workbook.xml.rels"))
        for rel in rr:
            rid = rel.attrib.get("Id", "")
            tgt = _resolve_xlsx_target(rel.attrib.get("Target", ""))
            if rid:
                rels_map[rid] = tgt
    wb_root = ET.fromstring(zf.read("xl/workbook.xml"))
    sheet_items: list[tuple[str, str]] = []
    for idx, sh in enumerate(wb_root.iter(f"{ns_m}sheet"), 1):
        sname = sh.attrib.get("name", f"Sheet{idx}")
        rid = sh.attrib.get(f"{ns_r}id", "")
        target = rels_map.get(rid, f"xl/worksheets/sheet{idx}.xml")
        sheet_items.append((sname, target))
    return sheet_items


def _read_xlsx_stdlib(path: str, sheet: str | None = None) -> dict[str, list[list[Any]]]:
    """Read XLSX sheets via stdlib zipfile + XML (used when openpyxl is absent)."""
    ns_m = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
    ns_r = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
    out: dict[str, list[list[Any]]] = {}
    with zipfile.ZipFile(path, "r") as zf:
        names = set(zf.namelist())
        shared: list[str] = []
        if "xl/sharedStrings.xml" in names:
            ss_root = ET.fromstring(zf.read("xl/sharedStrings.xml"))
            for si in ss_root.findall(f"{ns_m}si"):
                shared.append("".join(t.text or "" for t in si.iter(f"{ns_m}t")))
        sheet_items = _load_xlsx_rels_and_sheets(zf, names, ns_m, ns_r)
        if sheet is not None:
            avail = [s for s, _ in sheet_items]
            sheet_items = [it for it in sheet_items if it[0] == sheet]
            if not sheet_items:
                raise KeyError(f"Sheet not found: {sheet}. Available: {avail}")
        for sname, target in sheet_items:
            if target not in names:
                continue
            ws_root = ET.fromstring(zf.read(target))
            rows_out: list[list[Any]] = []
            for row_el in ws_root.iter(f"{ns_m}row"):
                row_vals: dict[int, Any] = {}
                max_c = -1
                for c_el in row_el.findall(f"{ns_m}c"):
                    ci = _col_idx(c_el.attrib.get("r", "A1"))
                    max_c = max(max_c, ci)
                    ctype = c_el.attrib.get("t", "")
                    if ctype == "inlineStr":
                        val: Any = "".join(t.text or "" for t in c_el.iter(f"{ns_m}t"))
                    else:
                        v_el = c_el.find(f"{ns_m}v")
                        if v_el is None or v_el.text is None:
                            val = None
                        elif ctype == "s":
                            si_idx = int(v_el.text)
                            val = shared[si_idx] if 0 <= si_idx < len(shared) else v_el.text
                        elif ctype == "b":
                            val = v_el.text == "1"
                        elif ctype in ("str", "e"):
                            val = v_el.text
                        else:
                            try:
                                fval = float(v_el.text)
                                val = int(fval) if fval.is_integer() else fval
                            except ValueError:
                                val = v_el.text
                    row_vals[ci] = val
                if max_c >= 0:
                    rows_out.append([row_vals.get(i) for i in range(max_c + 1)])
            out[sname] = rows_out
    return out


def read_xlsx_sheets(path: str, sheet: str | None = None) -> dict[str, dict[str, Any]]:
    """Read XLSX sheets via stdlib XML preserving cell coords, formulas, and raw values (no LibreOffice)."""
    ns_m = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
    ns_r = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
    out: dict[str, dict[str, Any]] = {}
    with zipfile.ZipFile(path, "r") as zf:
        names = set(zf.namelist())
        shared: list[str] = []
        if "xl/sharedStrings.xml" in names:
            ss_root = ET.fromstring(zf.read("xl/sharedStrings.xml"))
            for si in ss_root.findall(f"{ns_m}si"):
                shared.append("".join(t.text or "" for t in si.iter(f"{ns_m}t")))
        sheet_items = _load_xlsx_rels_and_sheets(zf, names, ns_m, ns_r)
        if sheet is not None:
            avail = [s for s, _ in sheet_items]
            sheet_items = [it for it in sheet_items if it[0] == sheet]
            if not sheet_items:
                raise KeyError(f"Sheet not found: {sheet}. Available: {avail}")
        for sname, target in sheet_items:
            if target not in names:
                continue
            ws_root = ET.fromstring(zf.read(target))
            cells: dict[str, Any] = {}
            formulas: dict[str, str] = {}
            merged_cells = [el.attrib["ref"] for el in ws_root.iter(f"{ns_m}mergeCell") if "ref" in el.attrib]
            max_row = 0
            max_col = 0
            for row_el in ws_root.iter(f"{ns_m}row"):
                row_r = row_el.attrib.get("r")
                if row_r:
                    rnum = int(row_r)
                else:
                    c_digits = next((m.group(1) for c_el in row_el.findall(f"{ns_m}c") if (m := re.search(r"(\d+)$", c_el.attrib.get("r", "")))), None)
                    rnum = int(c_digits) if c_digits else max_row + 1
                if rnum > max_row:
                    max_row = rnum
                col_idx = 0
                for c_el in row_el.findall(f"{ns_m}c"):
                    ref = c_el.attrib.get("r", "")
                    if not ref:
                        col_idx += 1
                        ref = f"{_col_letter(col_idx)}{rnum}"
                    else:
                        col_idx = _col_idx(ref) + 1
                    ci = _col_idx(ref) + 1
                    if ci > max_col:
                        max_col = ci
                    f_el = c_el.find(f"{ns_m}f")
                    if f_el is not None:
                        if f_el.text:
                            formulas[ref] = "=" + f_el.text.lstrip("=")
                        elif f_el.attrib.get("t") == "shared":
                            formulas[ref] = ""
                    ctype = c_el.attrib.get("t", "")
                    if ctype == "inlineStr":
                        val: Any = "".join(t.text or "" for t in c_el.iter(f"{ns_m}t"))
                    else:
                        v_el = c_el.find(f"{ns_m}v")
                        if v_el is None or v_el.text is None:
                            val = None
                        elif ctype == "s":
                            si_idx = int(v_el.text)
                            val = shared[si_idx] if 0 <= si_idx < len(shared) else v_el.text
                        elif ctype == "b":
                            val = v_el.text == "1"
                        elif ctype in ("str", "e"):
                            val = v_el.text
                        else:
                            try:
                                fval = float(v_el.text)
                                val = int(fval) if fval.is_integer() else fval
                            except ValueError:
                                val = v_el.text
                    cells[ref] = val
            out[sname] = {"max_row": max_row, "max_col": max_col, "cells": cells, "formulas": formulas, "merged_cells": merged_cells}
    return out


def _serialize_xml_local_ns(elem: ET.Element, default_ns_uri: str) -> bytes:
    """Serialize an ElementTree element with clean default namespace without mutating global ET state."""
    raw = ET.tostring(elem, encoding="utf-8", xml_declaration=True).decode("utf-8")
    root_match = re.search(r"<[A-Za-z0-9_:-]+[^>]*>", raw)
    if not root_match:
        return raw.encode("utf-8")
    root_tag = root_match.group(0)
    decls = re.findall(r'xmlns:(ns\d+)="([^"]+)"', root_tag)
    default_pfx = None
    rel_pfx = None
    rel_uri = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
    for pfx, uri in decls:
        if uri == default_ns_uri:
            default_pfx = pfx
        elif uri == rel_uri:
            rel_pfx = pfx
    if default_pfx:
        raw = raw.replace(f'xmlns:{default_pfx}="{default_ns_uri}"', f'xmlns="{default_ns_uri}"', 1)
        raw = re.sub(rf"<(/?){re.escape(default_pfx)}:", r"<\1", raw)
    if rel_pfx and 'xmlns:r="' not in root_tag:
        raw = raw.replace(f'xmlns:{rel_pfx}="{rel_uri}"', f'xmlns:r="{rel_uri}"', 1)
        raw = re.sub(rf"<(/?){re.escape(rel_pfx)}:", r"<\1r:", raw)
        raw = re.sub(rf"(\s){re.escape(rel_pfx)}:([A-Za-z_])", r"\1r:\2", raw)
    return raw.encode("utf-8")


def _set_full_calc_on_load(wb_xml: bytes) -> bytes:
    txt = wb_xml.decode("utf-8")
    m = re.search(r"<(?:\w+:)?calcPr\b[^>]*>", txt)
    if m:
        tag = m.group(0)
        if re.search(r"\bfullCalcOnLoad\s*=", tag):
            new_tag = re.sub(r'\bfullCalcOnLoad\s*=\s*["\'][^"\']*["\']', 'fullCalcOnLoad="1"', tag)
        elif tag.endswith("/>"):
            new_tag = tag[:-2] + ' fullCalcOnLoad="1"/>'
        else:
            new_tag = tag[:-1] + ' fullCalcOnLoad="1">'
        txt = txt[:m.start()] + new_tag + txt[m.end():]
    else:
        m_end = re.search(r"</(\w+:)?workbook>", txt)
        if m_end:
            pfx = m_end.group(1) or ""
            txt = txt[:m_end.start()] + f'<{pfx}calcPr fullCalcOnLoad="1"/>' + txt[m_end.start():]
    return txt.encode("utf-8")


def update_xlsx_cells(path: str, sheet: str | None, updates: dict[str, Any], out_path: str | None = None) -> str:
    """Update specific cell refs (e.g. {'C2': 150000, 'D2': 'Đạt'}) in an existing XLSX without openpyxl.

    Preserves all other sheets, styles, and formatting. Values starting with '=' are written as formulas.
    Removes stale calcChain.xml and sets fullCalcOnLoad="1" in workbook.xml.
    """
    ns_m_uri = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
    ns_m = "{" + ns_m_uri + "}"
    ns_r = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
    xml_space_attr = "{http://www.w3.org/XML/1998/namespace}space"
    dest = out_path or path
    with zipfile.ZipFile(path, "r") as zin:
        names = set(zin.namelist())
        sheet_items = _load_xlsx_rels_and_sheets(zin, names, ns_m, ns_r)
        target_xml = None
        for sname, tgt in sheet_items:
            if target_xml is None and (sheet is None or sname == sheet):
                target_xml = tgt
        if not target_xml or target_xml not in names:
            avail = [s for s, _ in sheet_items]
            raise ValueError(f"Sheet not found: {sheet}. Available: {avail}")
        ws_root = ET.fromstring(zin.read(target_xml))
        sheet_data = ws_root.find(f"{ns_m}sheetData")
        if sheet_data is None:
            sheet_data = ET.SubElement(ws_root, f"{ns_m}sheetData")
        rows_by_num: dict[int, ET.Element] = {}
        for r_el in sheet_data.findall(f"{ns_m}row"):
            rn = int(r_el.attrib.get("r", 0) or 0)
            if rn > 0:
                rows_by_num[rn] = r_el
        for ref_raw, val in updates.items():
            ref = str(ref_raw).strip().upper()
            if not _CELL_REF_RE.fullmatch(ref):
                raise ValueError(f"Invalid cell ref: {ref_raw!r}")
            rnum = int("".join(ch for ch in ref if ch.isdigit()))
            r_el = rows_by_num.get(rnum)
            if r_el is None:
                r_el = ET.Element(f"{ns_m}row", {"r": str(rnum)})
                inserted = False
                for i, ex_r in enumerate(list(sheet_data)):
                    ex_rn = int(ex_r.attrib.get("r", 0) or 0)
                    if ex_rn > rnum:
                        sheet_data.insert(i, r_el)
                        inserted = True
                        break
                if not inserted:
                    sheet_data.append(r_el)
                rows_by_num[rnum] = r_el
            c_el = None
            target_ci = _col_idx(ref)
            for ex_c in r_el.findall(f"{ns_m}c"):
                if ex_c.attrib.get("r", "").upper() == ref:
                    c_el = ex_c
                    break
            if c_el is None:
                c_el = ET.Element(f"{ns_m}c", {"r": ref})
                inserted_c = False
                for i, ex_c in enumerate(list(r_el)):
                    if _col_idx(ex_c.attrib.get("r", "A1")) > target_ci:
                        r_el.insert(i, c_el)
                        inserted_c = True
                        break
                if not inserted_c:
                    r_el.append(c_el)
            style_attr = c_el.attrib.get("s")
            for child in list(c_el):
                c_el.remove(child)
            c_el.attrib.clear()
            c_el.attrib["r"] = ref
            if style_attr is not None:
                c_el.attrib["s"] = style_attr
            if val is None:
                pass
            elif isinstance(val, bool):
                c_el.attrib["t"] = "b"
                v_el = ET.SubElement(c_el, f"{ns_m}v")
                v_el.text = "1" if val else "0"
            elif isinstance(val, (int, float)):
                if isinstance(val, float) and not math.isfinite(val):
                    pass
                else:
                    v_el = ET.SubElement(c_el, f"{ns_m}v")
                    v_el.text = str(val)
            elif isinstance(val, str) and val.startswith("=") and len(val) > 1:
                f_el = ET.SubElement(c_el, f"{ns_m}f")
                f_el.text = val[1:]
            else:
                c_el.attrib["t"] = "inlineStr"
                is_el = ET.SubElement(c_el, f"{ns_m}is")
                t_el = ET.SubElement(is_el, f"{ns_m}t")
                t_el.set(xml_space_attr, "preserve")
                t_el.text = str(val)
        new_xml = _serialize_xml_local_ns(ws_root, ns_m_uri)
        tmp_dest = dest + ".tmp"
        with zipfile.ZipFile(tmp_dest, "w", zipfile.ZIP_DEFLATED) as zout:
            for item in zin.infolist():
                if item.filename.lower() == "xl/calcchain.xml":
                    continue
                if item.filename == target_xml:
                    data = new_xml
                elif item.filename == "[Content_Types].xml":
                    data = re.sub(
                        rb'<Override\b[^>]*calcChain\.xml[^>]*(?:/>|>\s*</Override>)',
                        b"",
                        zin.read(item.filename),
                        flags=re.I,
                    )
                elif item.filename == "xl/_rels/workbook.xml.rels":
                    data = re.sub(
                        rb'<Relationship\b[^>]*calcChain[^>]*(?:/>|>\s*</Relationship>)',
                        b"",
                        zin.read(item.filename),
                        flags=re.I,
                    )
                elif item.filename == "xl/workbook.xml":
                    data = _set_full_calc_on_load(zin.read(item.filename))
                else:
                    data = zin.read(item.filename)
                zout.writestr(item, data)
    os.replace(tmp_dest, dest)
    return dest


def read_table(path: str, sheet: str | None = None) -> list[dict[str, Any]]:
    """Read CSV, JSON, or XLSX into a list of dicts with automatic encoding/delimiter detection."""
    low = path.lower()
    if low.endswith(".json"):
        data = read_json(path)
        return data if isinstance(data, list) else [data]
    if low.endswith(".xlsx") or low.endswith(".xls"):
        tmp_dir = None
        target = path
        if low.endswith(".xls"):
            target, tmp_dir = _convert_xls_to_xlsx(path)
        try:
            try:
                import openpyxl
            except ModuleNotFoundError:
                sheets = _read_xlsx_stdlib(target, sheet=sheet)
                rows = next(iter(sheets.values()), []) if sheets else []
            else:
                wb = openpyxl.load_workbook(target, read_only=True, data_only=True)
                try:
                    if sheet is not None:
                        if sheet not in wb.sheetnames:
                            raise KeyError(f"Sheet not found: {sheet}. Available: {wb.sheetnames}")
                        ws = wb[sheet]
                    else:
                        ws = wb[wb.sheetnames[0]]
                    rows = list(ws.iter_rows(values_only=True))
                finally:
                    wb.close()
        finally:
            if tmp_dir:
                shutil.rmtree(tmp_dir, ignore_errors=True)
        rows = [r for r in rows if any(v is not None and str(v).strip() != "" for v in r)]
        if not rows:
            return []
        headers: list[str] = []
        seen: dict[str, int] = {}
        for i, c in enumerate(rows[0]):
            h = str(c).strip() if c is not None else f"col_{i}"
            if h in seen:
                seen[h] += 1
                headers.append(f"{h}_{seen[h]}")
            else:
                seen[h] = 1
                headers.append(h)
        return [
            {headers[i]: (r[i] if i < len(r) else None) for i in range(len(headers))}
            for r in rows[1:]
        ]
    with open(path, "rb") as fb:
        raw_bytes = fb.read()
    raw_all, _enc_used = decode_vn_bytes(raw_bytes)
    sample = raw_all[:4096]
    try:
        delim = csv.Sniffer().sniff(sample, delimiters=",;\t").delimiter
    except csv.Error:
        counts: dict[str, int] = {}
        for cand in (",", ";", "\t"):
            in_quote = False
            n = 0
            for ch in sample:
                if ch == '"':
                    in_quote = not in_quote
                elif ch == cand and not in_quote:
                    n += 1
            counts[cand] = n
        delim = max(counts, key=counts.get)
    reader = csv.DictReader(io.StringIO(raw_all, newline=""), delimiter=delim)
    return [dict(r) for r in reader]


def recalc_xlsx(path: str, timeout: int = 30) -> list[str]:
    """Recalculate XLSX formulas via LibreOffice in an isolated temp dir; replace atomically."""
    prof_dir = tempfile.mkdtemp(prefix="lo_prof_")
    out_tmp = tempfile.mkdtemp(prefix="lo_out_")
    stderr_snip = ""
    try:
        res = subprocess.run(
            [
                "libreoffice",
                "--headless",
                f"-env:UserInstallation=file://{prof_dir}",
                "--convert-to",
                "xlsx",
                "--outdir",
                out_tmp,
                path,
            ],
            check=False,
            timeout=timeout,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        stderr_snip = (res.stderr or "").strip()[:300]
        converted = os.path.join(out_tmp, os.path.splitext(os.path.basename(path))[0] + ".xlsx")
        if os.path.isfile(converted) and os.path.getsize(converted) > 0:
            stage = path + ".recalc.tmp"
            shutil.copy2(converted, stage)
            os.replace(stage, path)
        else:
            detail = f" ({stderr_snip})" if stderr_snip else ""
            return [f"recalc_xlsx: LibreOffice did not output recalculated file for {path}{detail}"]
    except (subprocess.TimeoutExpired, FileNotFoundError) as e:
        return [f"recalc_xlsx: {e}"]
    finally:
        shutil.rmtree(prof_dir, ignore_errors=True)
        shutil.rmtree(out_tmp, ignore_errors=True)
    return _scan_xlsx_formula_errors(path)


def _scan_xlsx_formula_errors(path: str) -> list[str]:
    errs: list[str] = []
    try:
        import openpyxl
    except ModuleNotFoundError:
        for sname, sdata in read_xlsx_sheets(path).items():
            cells = sdata["cells"]
            formulas = sdata["formulas"]
            for ref, ftxt in formulas.items():
                if cells.get(ref) is None:
                    errs.append(f"{sname}!{ref}: uncached formula {ftxt[:40]}")
            for ref, cv in cells.items():
                if isinstance(cv, str) and any(t in cv for t in _XLSX_ERR_TOKENS):
                    errs.append(f"{sname}!{ref}: {cv}")
        return errs[:20]
    wb_f = openpyxl.load_workbook(path, read_only=True, data_only=False)
    wb_v = openpyxl.load_workbook(path, read_only=True, data_only=True)
    try:
        for name in wb_f.sheetnames:
            rows_f = wb_f[name].iter_rows(values_only=True)
            rows_v = wb_v[name].iter_rows(values_only=True)
            for ridx, (rf, rv) in enumerate(itertools.zip_longest(rows_f, rows_v, fillvalue=()), 1):
                for cidx, (cf, cv) in enumerate(itertools.zip_longest(rf or (), rv or (), fillvalue=None), 1):
                    if isinstance(cf, str) and cf.startswith("=") and cv is None:
                        errs.append(f"{name}!R{ridx}C{cidx}: uncached formula {cf[:40]}")
                    elif isinstance(cv, str) and any(t in cv for t in _XLSX_ERR_TOKENS):
                        errs.append(f"{name}!R{ridx}C{cidx}: {cv}")
    finally:
        wb_f.close()
        wb_v.close()
    return errs[:20]


def _col_letter(idx: int) -> str:
    out = ""
    n = idx
    while n > 0:
        n, rem = divmod(n - 1, 26)
        out = chr(65 + rem) + out
    return out


def _sanitize_sheet_names(raw_names: list[Any]) -> list[str]:
    used: set[str] = set()
    out: list[str] = []
    for idx, raw in enumerate(raw_names, 1):
        base = re.sub(r"[:\\/?*\[\]]", "_", str(raw)).strip() or f"Sheet{idx}"
        base = base[:31]
        name = base
        if name.lower() in used:
            n = 2
            while True:
                sfx = f"_{n}"
                cand = f"{base[:31 - len(sfx)]}{sfx}"
                if cand.lower() not in used:
                    name = cand
                    break
                n += 1
        used.add(name.lower())
        out.append(name)
    return out


def _normalize_xlsx_rows(rows: Any) -> list[list[Any]]:
    """Accept list[list] or list[dict] (auto-derives ordered header row from dict keys)."""
    if not rows:
        return []
    seq = list(rows)
    if isinstance(seq[0], dict):
        headers: list[str] = []
        seen: set[str] = set()
        for r in seq:
            if isinstance(r, dict):
                for k in r.keys():
                    ks = str(k)
                    if ks not in seen:
                        seen.add(ks)
                        headers.append(ks)
        out: list[list[Any]] = [headers]
        for r in seq:
            if isinstance(r, dict):
                out.append([r.get(h, "") for h in headers])
            elif isinstance(r, (list, tuple)):
                out.append(list(r))
        return out
    return [list(r) if isinstance(r, (list, tuple)) else [r] for r in seq]


def _write_xlsx_stdlib(path: str, sheets: dict[str, list[Any]]) -> None:
    """Minimal pure-stdlib XLSX writer used when openpyxl is not installed."""
    from xml.sax.saxutils import escape as _esc

    items = list(sheets.items()) or [("Sheet1", [])]
    sheet_names = _sanitize_sheet_names([k for k, _ in items])
    ct_overrides = "".join(
        f'<Override PartName="/xl/worksheets/sheet{i}.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
        for i in range(1, len(items) + 1)
    )
    content_types = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/xl/workbook.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
        f"{ct_overrides}</Types>"
    )
    rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" '
        'Target="xl/workbook.xml"/></Relationships>'
    )
    wb_sheet_parts: list[str] = []
    for i, name in enumerate(sheet_names, 1):
        esc_name = _esc(name, {'"': "&quot;"})
        wb_sheet_parts.append(f'<sheet name="{esc_name}" sheetId="{i}" r:id="rId{i}"/>')
    wb_sheets = "".join(wb_sheet_parts)
    workbook = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        f"<sheets>{wb_sheets}</sheets></workbook>"
    )
    wb_rels_items = "".join(
        f'<Relationship Id="rId{i}" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" '
        f'Target="worksheets/sheet{i}.xml"/>'
        for i in range(1, len(items) + 1)
    )
    wb_rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        f"{wb_rels_items}</Relationships>"
    )
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", content_types)
        zf.writestr("_rels/.rels", rels)
        zf.writestr("xl/workbook.xml", workbook)
        zf.writestr("xl/_rels/workbook.xml.rels", wb_rels)
        for i, (_, raw_rows) in enumerate(items, 1):
            rows = _normalize_xlsx_rows(raw_rows)
            row_xmls: list[str] = []
            for r_idx, row in enumerate(rows, 1):
                cells: list[str] = []
                for c_idx, val in enumerate(row, 1):
                    if val is None:
                        continue
                    ref = f"{_col_letter(c_idx)}{r_idx}"
                    if isinstance(val, bool):
                        cells.append(f'<c r="{ref}" t="b"><v>{1 if val else 0}</v></c>')
                    elif isinstance(val, (int, float)):
                        if isinstance(val, float) and not math.isfinite(val):
                            continue
                        cells.append(f'<c r="{ref}"><v>{val}</v></c>')
                    else:
                        s = str(val)
                        if s.startswith("=") and len(s) > 1:
                            cells.append(f'<c r="{ref}"><f>{_esc(s[1:])}</f></c>')
                        else:
                            cells.append(f'<c r="{ref}" t="inlineStr"><is><t xml:space="preserve">{_esc(s)}</t></is></c>')
                row_xmls.append(f'<row r="{r_idx}">{"".join(cells)}</row>')
            ws_xml = (
                '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
                f'<sheetData>{"".join(row_xmls)}</sheetData></worksheet>'
            )
            zf.writestr(f"xl/worksheets/sheet{i}.xml", ws_xml)


def write_xlsx(path: str, sheets: dict[str, list[Any]], recalc: bool = True) -> str:
    """Write dict of {sheet_name: list[list] | list[dict]} to XLSX; falls back to stdlib if openpyxl is missing.

    When recalc=True (default), runs recalc_xlsx and stores errors in LAST_RECALC_ERRORS.
    """
    global LAST_RECALC_ERRORS
    os.makedirs(os.path.dirname(os.path.abspath(path)) or ".", exist_ok=True)
    try:
        import openpyxl
    except ModuleNotFoundError:
        _write_xlsx_stdlib(path, sheets)
    else:
        items = list(sheets.items()) or [("Sheet1", [])]
        sheet_names = _sanitize_sheet_names([k for k, _ in items])
        wb = openpyxl.Workbook()
        first = True
        for name, (_, raw_rows) in zip(sheet_names, items):
            ws = wb.active if first else wb.create_sheet(title=name)
            ws.title = name
            first = False
            for row in _normalize_xlsx_rows(raw_rows):
                clean_row = [None if isinstance(v, float) and not math.isfinite(v) else v for v in row]
                ws.append(clean_row)
        wb.save(path)
    if recalc:
        errs = recalc_xlsx(path)
        LAST_RECALC_ERRORS = list(errs)
        if errs:
            print(f"[vnpt_kit WARN] recalc_xlsx errors: {errs}", file=sys.stderr)
    else:
        LAST_RECALC_ERRORS = []
    return path


def parse_vn_date(val: Any) -> _dt.date | None:
    """Parse common Vietnamese/ISO dates ('dd/mm/yyyy', 'ngày D tháng M năm YYYY') or Excel serial numbers."""
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, _dt.datetime):
        return val.date()
    if isinstance(val, _dt.date):
        return val
    if isinstance(val, (int, float)) and 20000 < val < 80000:
        return (_dt.datetime(1899, 12, 30) + _dt.timedelta(days=int(val))).date()
    s = re.sub(r"\s+", " ", unicodedata.normalize("NFC", str(val))).strip()
    s_date = re.sub(
        r"(?:[T ]\d{1,2}:\d{2}(?::\d{2})?(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?)\s*$",
        "",
        s,
        flags=re.I,
    ).strip()
    for pat, order in (
        (r"^(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})$", ("y", "m", "d")),
        (r"^(\d{1,2})[-/.](\d{1,2})[-/.](\d{4})$", ("d", "m", "y")),
        (r"^(\d{1,2})[-/.](\d{1,2})[-/.](\d{2})$", ("d", "m", "y2")),
        (r"^ngày\s+(\d{1,2})\s+tháng\s+(\d{1,2})\s+năm\s+(\d{4})$", ("d", "m", "y")),
    ):
        m = re.match(pat, s_date, flags=re.I)
        if m:
            nums = [int(x) for x in m.groups()]
            d = dict(zip(order, nums))
            y = d.get("y", 2000 + d.get("y2", 0))
            try:
                return _dt.date(y, d["m"], d["d"])
            except ValueError:
                return None
    return None

def parse_vn_number(val: Any) -> float | None:
    """Parse Vietnamese formatted numbers (e.g. '1.234.567,5 vnd', '(1.250)', '0.125', '1,2 triệu')."""
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        out = float(val)
        return out if math.isfinite(out) else None
    s = unicodedata.normalize("NFC", str(val)).replace("\xa0", " ").replace("\u202f", " ").replace("\u200b", "")
    s = s.strip().lower()
    if not s:
        return None
    neg = False
    if s.startswith("(") and s.endswith(")"):
        neg = True
        s = s[1:-1].strip()
    s = re.sub(r"(?<![^\W\d_])(?:vnd|vnđ|đồng|đ)(?![^\W\d_])", " ", s)
    s = re.sub(r"\s*%\s*$", "", s)
    s = re.sub(r"\s+", " ", s).strip()
    if not s:
        return None
    if s.startswith("(") and s.endswith(")"):
        neg = not neg
        s = s[1:-1].strip()
        if not s:
            return None
    mult = 1.0
    for unit, factor in (
        ("tỷ", 1_000_000_000.0),
        ("triệu", 1_000_000.0),
        ("nghìn", 1_000.0),
        ("ngàn", 1_000.0),
        ("tr", 1_000_000.0),
        ("k", 1_000.0),
    ):
        if s.endswith(unit):
            cand = s[:-len(unit)].strip()
            if cand and cand[-1].isdigit():
                mult = factor
                s = cand
                break
    s = s.replace(" ", "")
    if not s:
        return None
    if s.startswith("-"):
        neg = not neg
        s = s[1:]
    elif s.startswith("+"):
        s = s[1:]
    if not s:
        return None
    if "," in s and "." in s:
        if s.rfind(",") > s.rfind("."):
            s = s.replace(".", "").replace(",", ".")
        else:
            s = s.replace(",", "")
    elif s.count(".") >= 2:
        s = s.replace(".", "")
    elif s.count(".") == 1:
        int_part, frac_part = s.split(".")
        if len(frac_part) == 3 and int_part not in ("", "0"):
            s = int_part + frac_part
    elif s.count(",") >= 2:
        s = s.replace(",", "")
    elif s.count(",") == 1:
        int_part, frac_part = s.split(",")
        if len(frac_part) == 3 and int_part not in ("", "0"):
            s = int_part + frac_part
        else:
            s = int_part + "." + frac_part
    try:
        num = float(s) * mult
    except ValueError:
        return None
    if not math.isfinite(num):
        return None
    return -num if neg else num

def normalize_nfc(text: str) -> str:
    """Normalize Vietnamese Unicode to NFC and collapse redundant spaces."""
    return re.sub(r"[ \t]+", " ", unicodedata.normalize("NFC", text or "")).strip()


class _FormExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.forms: list[dict[str, Any]] = []
        self._cur: dict[str, Any] | None = None
        self._cur_select: dict[str, Any] | None = None
        self._cur_option: dict[str, Any] | None = None
        self._cur_textarea: dict[str, Any] | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        ad_keys = {k.lower() for k, _ in attrs}
        ad = {k.lower(): ("" if v is None else v) for k, v in attrs}
        if tag == "form":
            self._cur = {
                "action": ad.get("action", ""),
                "method": (ad.get("method") or "GET").upper(),
                "enctype": ad.get("enctype", ""),
                "fields": [],
            }
        elif self._cur is None:
            return
        elif tag == "input":
            itype = ad.get("type", "").lower()
            field: dict[str, Any] = {
                "tag": "input",
                "name": ad.get("name", ""),
                "type": itype,
                "value": ad.get("value", ""),
            }
            if itype in ("checkbox", "radio"):
                field["checked"] = "checked" in ad_keys
            self._cur["fields"].append(field)
        elif tag == "select":
            self._cur_select = {
                "tag": "select",
                "name": ad.get("name", ""),
                "type": "select",
                "value": "",
                "multiple": "multiple" in ad_keys,
                "options": [],
            }
        elif tag == "option" and self._cur_select is not None:
            self._cur_option = {
                "has_value": "value" in ad_keys,
                "value": ad.get("value", ""),
                "selected": "selected" in ad_keys,
                "text": [],
            }
        elif tag == "textarea":
            self._cur_textarea = {
                "tag": "textarea",
                "name": ad.get("name", ""),
                "type": "textarea",
                "value": [],
            }
        elif tag == "button" and ad.get("name"):
            self._cur["fields"].append({
                "tag": "button",
                "name": ad.get("name", ""),
                "type": (ad.get("type") or "submit").lower(),
                "value": ad.get("value", ""),
            })

    def handle_data(self, data: str) -> None:
        if self._cur_option is not None:
            self._cur_option["text"].append(data)
        elif self._cur_textarea is not None:
            self._cur_textarea["value"].append(data)

    def _finish_option(self) -> None:
        if self._cur_option is None or self._cur_select is None:
            return
        text = re.sub(r"\s+", " ", "".join(self._cur_option["text"])).strip()
        val = self._cur_option["value"] if self._cur_option["has_value"] else text
        opt: dict[str, Any] = {"value": val, "text": text, "selected": self._cur_option["selected"]}
        self._cur_select["options"].append(opt)
        self._cur_option = None

    def handle_endtag(self, tag: str) -> None:
        if tag == "option" and self._cur_option is not None:
            self._finish_option()
        elif tag == "select" and self._cur_select is not None and self._cur is not None:
            self._finish_option()
            opts = self._cur_select["options"]
            sel_vals = [o["value"] for o in opts if o["selected"]]
            if self._cur_select.pop("multiple", False):
                self._cur_select["value"] = sel_vals
            elif sel_vals:
                self._cur_select["value"] = sel_vals[-1]
            else:
                self._cur_select["value"] = ""
            self._cur["fields"].append(self._cur_select)
            self._cur_select = None
        elif tag == "textarea" and self._cur_textarea is not None and self._cur is not None:
            self._cur_textarea["value"] = "".join(self._cur_textarea["value"]).strip()
            self._cur["fields"].append(self._cur_textarea)
            self._cur_textarea = None
        elif tag == "form" and self._cur is not None:
            self.forms.append(self._cur)
            self._cur = None
            self._cur_select = None
            self._cur_option = None
            self._cur_textarea = None


def http_forms(html_text: str) -> list[dict[str, Any]]:
    """Return list[dict], each containing action, method, enctype, and fields for an HTML form."""
    p = _FormExtractor()
    p.feed(html_text or "")
    p.close()
    return p.forms


def discover_write_endpoints(text: str) -> list[dict[str, str]]:
    """Find likely mutation endpoints in HTML forms and JS request calls."""
    source = text or ""
    found: list[dict[str, str]] = []
    mut_methods = {"POST", "PUT", "PATCH", "DELETE"}
    for form in http_forms(source):
        method = str(form.get("method") or "GET").upper()
        if method not in mut_methods:
            continue
        fields = form.get("fields", [])
        names = [str(field.get("name", "")).strip() for field in fields if isinstance(field, dict)]
        found.append({
            "method": method,
            "path": str(form.get("action") or "").strip(),
            "source": "form",
            "fields": ",".join(name for name in names if name),
        })

    call_re = re.compile(r"\b(?:fetch|api)\s*\(\s*(['\"])([^'\"\r\n]{1,500})\1\s*,([^)]{0,700})\)", re.IGNORECASE)
    method_re = re.compile(r"(?:\bmethod\s*:\s*['\"]?|\bMETHOD\s*=\s*['\"]?)(POST|PUT|PATCH|DELETE)\b", re.IGNORECASE)
    for match in call_re.finditer(source):
        method_match = method_re.search(match.group(3))
        if method_match:
            found.append({"method": method_match.group(1).upper(), "path": match.group(2).strip(), "source": "js"})

    helper_re = re.compile(
        r"\b(?:axios|\$)\s*\.\s*(post|put|patch|delete)\s*\(\s*(['\"])([^'\"\r\n]{1,500})\2",
        re.IGNORECASE,
    )
    for match in helper_re.finditer(source):
        found.append({"method": match.group(1).upper(), "path": match.group(3).strip(), "source": "js"})

    xhr_re = re.compile(
        r"\.open\s*\(\s*(['\"])(POST|PUT|PATCH|DELETE)\1\s*,\s*(['\"])([^'\"\r\n]{1,500})\3",
        re.IGNORECASE,
    )
    for match in xhr_re.finditer(source):
        found.append({"method": match.group(2).upper(), "path": match.group(4).strip(), "source": "js"})

    obj_re = re.compile(r"\{([^{}]{0,400})\}", re.DOTALL)
    url_re = re.compile(r"\b(?:url|endpoint|action)\s*:\s*(['\"])(/[^'\"\r\n]{1,500})\1", re.IGNORECASE)
    for match in obj_re.finditer(source):
        body = match.group(1)
        um = url_re.search(body)
        mm = method_re.search(body)
        if um and mm:
            found.append({"method": mm.group(1).upper(), "path": um.group(2).strip(), "source": "js"})

    out: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for item in found:
        key = (item["method"].upper(), item["path"])
        if key in seen or not key[1]:
            continue
        seen.add(key)
        out.append(item)
        if len(out) >= 50:
            break
    return out


def _parse_span_attr(val: str | None) -> int:
    try:
        n = int((val or "1").strip())
    except ValueError:
        return 1
    return max(1, min(n, 200))


def _expand_table_grid(raw_rows: list[list[tuple[str, int, int]]]) -> list[list[str]]:
    grid: dict[tuple[int, int], str] = {}
    max_r = 0
    max_c = 0
    for r_idx, row in enumerate(raw_rows):
        c_idx = 0
        for text, cs, rs in row:
            while (r_idx, c_idx) in grid:
                c_idx += 1
            for dr in range(rs):
                for dc in range(cs):
                    rr, cc = r_idx + dr, c_idx + dc
                    if (rr, cc) not in grid:
                        grid[(rr, cc)] = text
                    if rr + 1 > max_r:
                        max_r = rr + 1
                    if cc + 1 > max_c:
                        max_c = cc + 1
            c_idx += cs
    out_rows: list[list[str]] = []
    for r_idx in range(max_r):
        r_vals = [grid.get((r_idx, c_idx), "") for c_idx in range(max_c)]
        if any(r_vals):
            out_rows.append(r_vals)
    return out_rows


class _TableExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.tables: list[list[list[str]]] = []
        self._stack: list[dict[str, Any]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "table":
            slot = len(self.tables)
            self.tables.append([])
            self._stack.append({"slot": slot, "rows": [], "cur_row": None, "cur_cell": None})
        elif not self._stack:
            return
        elif tag == "tr":
            frame = self._stack[-1]
            if frame["cur_row"] is not None and frame["cur_row"]:
                frame["rows"].append(frame["cur_row"])
            frame["cur_row"] = []
            frame["cur_cell"] = None
        elif tag in ("td", "th"):
            frame = self._stack[-1]
            if frame["cur_row"] is None:
                frame["cur_row"] = []
            ad = {k.lower(): v for k, v in attrs}
            frame["cur_cell"] = {
                "parts": [],
                "colspan": _parse_span_attr(ad.get("colspan")),
                "rowspan": _parse_span_attr(ad.get("rowspan")),
            }

    def handle_data(self, data: str) -> None:
        if self._stack and self._stack[-1]["cur_cell"] is not None:
            self._stack[-1]["cur_cell"]["parts"].append(data)

    def handle_endtag(self, tag: str) -> None:
        if not self._stack:
            return
        frame = self._stack[-1]
        if tag in ("td", "th") and frame["cur_cell"] is not None:
            cell = frame["cur_cell"]
            txt = re.sub(r"\s+", " ", "".join(cell["parts"])).strip()
            if frame["cur_row"] is None:
                frame["cur_row"] = []
            frame["cur_row"].append((txt, cell["colspan"], cell["rowspan"]))
            frame["cur_cell"] = None
        elif tag == "tr" and frame["cur_row"] is not None:
            if frame["cur_row"]:
                frame["rows"].append(frame["cur_row"])
            frame["cur_row"] = None
            frame["cur_cell"] = None
        elif tag == "table":
            if frame["cur_cell"] is not None:
                cell = frame["cur_cell"]
                txt = re.sub(r"\s+", " ", "".join(cell["parts"])).strip()
                if frame["cur_row"] is None:
                    frame["cur_row"] = []
                frame["cur_row"].append((txt, cell["colspan"], cell["rowspan"]))
            if frame["cur_row"]:
                frame["rows"].append(frame["cur_row"])
            self._stack.pop()
            if frame["rows"]:
                self.tables[frame["slot"]] = _expand_table_grid(frame["rows"])


def extract_tables(html_text: str) -> list[list[dict[str, str]]]:
    """Extract HTML tables as lists of dicts (nested tables, colspan/rowspan, deduplicated headers)."""
    p = _TableExtractor()
    p.feed(html_text or "")
    p.close()
    out: list[list[dict[str, str]]] = []
    for tbl in p.tables:
        if len(tbl) < 2:
            continue
        used_hdr: set[str] = set()
        hdr: list[str] = []
        for i, raw_h in enumerate(tbl[0]):
            base = raw_h or f"col_{i}"
            name = base
            if name in used_hdr:
                n = 2
                while f"{base}_{n}" in used_hdr:
                    n += 1
                name = f"{base}_{n}"
            used_hdr.add(name)
            hdr.append(name)
        out.append([{hdr[i]: (r[i] if i < len(r) else "") for i in range(len(hdr))} for r in tbl[1:]])
    return out


_PAGER_RE = re.compile(r"(?:trang|page)\s*(\d+)\s*(?:/|of|trên)\s*(\d+)", re.I)
_PAGER_SINGLE_RE = re.compile(r"(?:trang|page)\s*(\d+)\b", re.I)
_TOTAL_RE = re.compile(r"(\d[\d.,]*)\s*(?:dòng|bản ghi|kết quả|rows|results|items|records)", re.I)
_PAGE_QS = ("page", "trang", "p", "offset", "start", "per", "per_page", "limit")
_PAGER_ENTITY_FILTER_QS = frozenset(("ma", "id", "sku", "q", "search", "code", "keyword"))
_PAGER_SEEN: dict = {}
_PAGER_WARNED_PATHS: set[str] = set()
_PAGER_UNHANDLED_EXCEPTION = False
_PAGER_STATE_PATH = "/tmp/work/pager_seen.json"


def _pager_completion_key(path: str, query: list[tuple[str, str]]) -> str:
    stable = sorted((k, v) for k, v in query if k.lower() not in _PAGER_ENTITY_FILTER_QS)
    return path + "?" + urllib.parse.urlencode(stable)


def _pager_saved_entry(key: str, state: Any) -> dict | None:
    if not isinstance(state, dict):
        return None
    pages = state.get("pages")
    seen = state.get("seen")
    if not isinstance(pages, int) or isinstance(pages, bool) or not isinstance(seen, list):
        return None
    path = state.get("path")
    if not isinstance(path, str):
        path = key.split("?", 1)[0]
    completion_key = state.get("completion_key")
    if not isinstance(completion_key, str):
        saved_query = urllib.parse.parse_qsl(key.split("?", 1)[1] if "?" in key else "")
        completion_key = _pager_completion_key(path, saved_query)
    complete = bool(state.get("complete", state.get("root_done", False)))
    return {
        "path": path,
        "completion_key": completion_key,
        "pages": pages,
        "total": state.get("total"),
        "has_next": bool(state.get("has_next")),
        "seen": {page for page in seen if isinstance(page, int) and not isinstance(page, bool)},
        "warned": bool(state.get("warned")),
        "complete": complete,
        "root_done": complete,
    }


def _pager_load_state() -> None:
    try:
        with open(_PAGER_STATE_PATH, "r", encoding="utf-8") as f:
            saved = json.load(f)
    except (OSError, ValueError, TypeError):
        return
    if not isinstance(saved, dict):
        return
    for key, state in saved.items():
        if not isinstance(key, str):
            continue
        parsed = _pager_saved_entry(key, state)
        if parsed is None:
            continue
        _PAGER_SEEN[key] = parsed
        if _PAGER_SEEN[key]["warned"]:
            _PAGER_WARNED_PATHS.add(key)


def _pager_save_state() -> None:
    try:
        os.makedirs(os.path.dirname(_PAGER_STATE_PATH), exist_ok=True)
        payload = {
            key: {
                **state,
                "seen": sorted(state["seen"]),
                "complete": bool(state.get("complete", state.get("root_done"))),
            }
            for key, state in _PAGER_SEEN.items()
        }
        try:
            with open(_PAGER_STATE_PATH, "r", encoding="utf-8") as f:
                saved = json.load(f)
        except (OSError, ValueError, TypeError):
            saved = {}
        if isinstance(saved, dict):
            for key, raw_state in saved.items():
                if not isinstance(key, str):
                    continue
                disk = _pager_saved_entry(key, raw_state)
                if disk is None:
                    continue
                current = payload.get(key)
                if current is None:
                    payload[key] = {**disk, "seen": sorted(disk["seen"])}
                    continue
                current["pages"] = max(current["pages"], disk["pages"])
                current["seen"] = sorted(set(current["seen"]) | disk["seen"])
                current["warned"] = bool(current.get("warned") or disk["warned"])
                current["complete"] = bool(current.get("complete") or disk["complete"])
                current["root_done"] = current["complete"]
                current["total"] = current.get("total") or disk["total"]
                current["has_next"] = bool(current.get("has_next") or disk["has_next"])
        fd, temp_path = tempfile.mkstemp(prefix="pager_seen_", suffix=".tmp", dir=os.path.dirname(_PAGER_STATE_PATH))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False)
            os.replace(temp_path, _PAGER_STATE_PATH)
        finally:
            if os.path.exists(temp_path):
                os.unlink(temp_path)
    except OSError:
        return


_pager_load_state()


class _PagerLinkParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.links: list[tuple[str, str, str]] = []
        self.current: dict[str, Any] | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() == "a" and self.current is None:
            values = {k.lower(): v or "" for k, v in attrs}
            self.current = {"href": values.get("href", ""), "rel": values.get("rel", ""), "text": []}

    def handle_data(self, data: str) -> None:
        if self.current is not None:
            self.current["text"].append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() == "a" and self.current is not None:
            self.links.append((self.current["href"], self.current["rel"], " ".join(self.current["text"])))
            self.current = None


def _pager_has_next(raw: str, page: int) -> bool:
    parser = _PagerLinkParser()
    parser.feed(raw)
    parser.close()
    for href, rel, label in parser.links:
        href_s = (href or "").strip()
        if not href_s or href_s == "#" or href_s.lower().startswith("javascript:") or href_s.lower().startswith("mailto:"):
            continue
        parsed = urllib.parse.urlsplit(href_s)
        query = urllib.parse.parse_qs(parsed.query)
        next_page = any(
            str(value).isdigit() and int(value) == page + 1
            for key in ("page", "trang", "p")
            for value in query.get(key, [])
        )
        disabled = "disabled" in (rel or "").lower() or "disabled" in (label or "").lower()
        if disabled:
            continue
        is_next = ("next" in (rel or "").lower().split()) or bool(re.search(r"\b(?:next|tiếp|sau)\b", label or "", re.I)) or (rel or "").lower().strip() == "next"
        compact = (label or "").strip() == str(page + 1)
        if next_page and (is_next or compact):
            return True
    return False

def pager_info(html_text):
    raw = html_text or ""
    plain = re.sub(r"<[^>]*>", " ", raw)
    plain = re.sub(r"&(?:nbsp|#160);", " ", plain, flags=re.I)
    m = _PAGER_RE.search(plain)
    t = _TOTAL_RE.search(plain)
    if m:
        pages = int(m.group(2))
        return {"page": int(m.group(1)), "pages": pages, "total": t.group(1) if t else None, "has_next": int(m.group(1)) < pages}
    m = _PAGER_SINGLE_RE.search(plain)
    if not m:
        return None
    page = int(m.group(1))
    container = re.search(
        r"<(\w+)\b(?=[^>]*(?:class|id)\s*=\s*['\"][^'\"]*(?:pagination|pager|paging)[^'\"]*['\"]|role\s*=\s*['\"]navigation['\"])[^>]*>(.*?)</\1\s*>",
        raw,
        re.I | re.S,
    )
    in_pager = bool(container and _PAGER_SINGLE_RE.search(re.sub(r"<[^>]*>", " ", container.group(2))))
    has_next = _pager_has_next(raw, page)
    if not in_pager and not has_next:
        return None
    return {"page": page, "pages": None, "total": t.group(1) if t else None, "has_next": has_next}


def _note_pager(url, html_text):
    info = pager_info(html_text)
    if info:
        sp = urllib.parse.urlsplit(url)
        qs = sorted((k, v) for k, v in urllib.parse.parse_qsl(sp.query) if k.lower() not in _PAGE_QS)
        key = sp.path + "?" + urllib.parse.urlencode(qs)
        st = _PAGER_SEEN.setdefault(key, {"path": sp.path, "completion_key": _pager_completion_key(sp.path, qs), "pages": 0, "total": None, "has_next": False, "seen": set(), "warned": False, "complete": False, "root_done": False})
        st.setdefault("path", sp.path)
        st.setdefault("completion_key", _pager_completion_key(sp.path, qs))
        st.setdefault("warned", False)
        st.setdefault("root_done", False)
        st.setdefault("complete", st["root_done"])
        if info["pages"] is not None:
            st["pages"] = max(st["pages"], info["pages"])
        st["total"] = info["total"] or st["total"]
        st["has_next"] = info["has_next"]
        st["seen"].add(info["page"])
        if st["pages"] and len(st["seen"]) >= st["pages"]:
            st["complete"] = True
            st["root_done"] = True
        _pager_save_state()


def _warn_pager():
    if _PAGER_UNHANDLED_EXCEPTION or getattr(sys, "last_value", None) is not None or sys.exc_info()[0] is not None:
        return
    for key, st in _PAGER_SEEN.items():
        pages = st["pages"]
        incomplete = len(st["seen"]) < pages if pages else st["has_next"]
        same_scope_done = any(
            other.get("completion_key") == st.get("completion_key") and other.get("pages") == pages
            and other.get("pages") and len(other["seen"]) >= other["pages"]
            and other.get("complete", other.get("root_done"))
            for other in _PAGER_SEEN.values()
        )
        if incomplete and not st.get("complete", st.get("root_done")) and not same_scope_done and not st.get("warned") and key not in _PAGER_WARNED_PATHS:
            current = max(st["seen"], default=0)
            total_pages = str(pages) if pages else "?"
            print(f"[PAGINATION INCOMPLETE] {key}: mới tải trang {current}/{total_pages} (khai báo {st['total'] or '?'} dòng) - lặp đủ mọi trang (`get_many`) rồi mới kết luận thiếu dữ liệu.", file=sys.stderr)
            _PAGER_WARNED_PATHS.add(key)
            st["warned"] = True
            _pager_save_state()


_PAGER_ORIGINAL_EXCEPTHOOK = sys.excepthook


def _pager_excepthook(exc_type, exc_value, traceback):
    global _PAGER_UNHANDLED_EXCEPTION
    _PAGER_UNHANDLED_EXCEPTION = True
    _PAGER_ORIGINAL_EXCEPTHOOK(exc_type, exc_value, traceback)


sys.excepthook = _pager_excepthook
atexit.register(_warn_pager)


def _log_write(
    method: str,
    url: str,
    status: int,
    body_bytes: bytes | None,
    resp_text: str,
    pairs: list | None = None,
    suspected_login_html: bool = False,
) -> None:
    m = method.upper()
    if m not in ("POST", "PUT", "PATCH", "DELETE"):
        return
    ok = (
        200 <= status < 400
        and not (status == 200 and _looks_uncommitted_200(resp_text))
        and not suspected_login_html
    )
    rec = {
        "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "method": m,
        "url": url,
        "status": int(status),
        "ok": ok,
        "payload_hash": hashlib.sha256(body_bytes or b"").hexdigest()[:16],
        "pairs": pairs or [],
        "err_preview": "" if ok else re.sub(r"\s+", " ", (resp_text or "")).strip()[:200],
        "response_preview": re.sub(r"\s+", " ", (resp_text or "")).strip()[:120] if ok else "",
    }
    if suspected_login_html:
        rec["suspected_login_html"] = True
    if _ACTIVE_PLAN_CTX.get("plan_key"):
        rec["plan_key"] = _ACTIVE_PLAN_CTX["plan_key"]
    if _ACTIVE_PLAN_CTX.get("item_id"):
        rec["item_id"] = _ACTIVE_PLAN_CTX["item_id"]
    try:
        log_dir = os.path.dirname(MUTATION_LOG_PATH)
        if log_dir:
            os.makedirs(log_dir, exist_ok=True)
        with _MUTATION_LOG_LOCK:
            with open(MUTATION_LOG_PATH, "a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception as exc:
        print(f"[vnpt_kit WARN] writes.jsonl: {exc}", file=sys.stderr)


_record_mutation = _log_write


def _looks_login_auth_html(body_text: str, content_type: str = "") -> bool:
    text = body_text or ""
    lowered = text.lower()
    content_lowered = (content_type or "").lower()
    if "html" not in content_lowered and not re.search(r"<!doctype html|<html\b|<form\b|<input\b", lowered, re.I):
        return False
    if re.search(
        r"đã\s*lưu|lưu\s*thành\s*công|cập\s*nhật\s*thành\s*công|successfully|operation\s+succeeded|successfully\s+saved|saved|updated",
        lowered,
        re.I,
    ):
        return False

    explicit_unauth = re.findall(
        r"<(?:title|h1|p)\b[^>]*>(.*?)</(?:title|h1|p)\s*>",
        text,
        re.I | re.S,
    )
    explicit_text = " ".join(re.sub(r"<[^>]+>", " ", block) for block in explicit_unauth)
    if re.search(r"chưa\s*đăng\s*nhập|unauthorized|authentication required|please sign in|vui lòng đăng nhập", explicit_text, re.I):
        return True

    login_indicators = r"đăng nhập|login|log in|sign in|đăng ký|authentication"
    heading_text = " ".join(
        re.sub(r"<[^>]+>", " ", block)
        for block in re.findall(r"<(?:title|h1)\b[^>]*>(.*?)</(?:title|h1)\s*>", text, re.I | re.S)
    )
    for form_match in re.finditer(r"<form\b([^>]*)>(.*?)</form\s*>", text, re.I | re.S):
        attrs = form_match.group(1)
        block = form_match.group(2)
        action_match = re.search(r"\baction\s*=\s*[\"']([^\"']*)[\"']", attrs, re.I)
        action = (action_match.group(1) if action_match else "").lower()
        login_action = bool(re.search(r"/(?:login|signin)(?:[/?#]|$)", action, re.I))
        password_input = bool(re.search(r"<input\b[^>]*\btype\s*=\s*[\"']password[\"']", block, re.I))
        if not (login_action or password_input):
            continue
        own_text = re.sub(r"<[^>]+>", " ", block)
        if login_action or re.search(login_indicators, own_text, re.I) or re.search(login_indicators, heading_text, re.I):
            return True
    return False


def _looks_uncommitted_200(body_text: str, content_type: str = "") -> bool:
    text = body_text or ""
    lowered = text.lower()
    if "json" in (content_type or "").lower() or lowered.lstrip().startswith(("{", "[")):
        try:
            obj = json.loads(text)
        except ValueError:
            obj = None
        if isinstance(obj, dict) and (bool(obj.get("error")) or obj.get("ok") is False or obj.get("success") is False):
            return True
    forms = [m.group(0) for m in re.finditer(r"<form\b(?=[^>]*\bmethod\s*=\s*(['\"]?)post\1)[^>]*>.*?</form\s*>", text, re.I | re.S)]
    headings = re.findall(r"<(?:title|h1|h2)\b[^>]*>.*?</(?:title|h1|h2)\s*>", text, re.I | re.S)
    confirmation_context = " ".join((*forms, *headings))
    if re.search(r"xác nhận|xac nhan|confirm|resubmit", confirmation_context, re.I):
        return True
    alert = re.search(r"<(?:div|p|span)\b(?=[^>]*(?:class\s*=\s*['\"][^'\"]*(?:error|alert-danger|alert-error)[^'\"]*['\"]|role\s*=\s*['\"]alert['\"]))[^>]*>.*?</(?:div|p|span)\s*>", text, re.I | re.S)
    error_headings = re.findall(r"<(?:title|h1)\b[^>]*>.*?</(?:title|h1)\s*>", text, re.I | re.S)
    return bool((alert and re.search(r"error|lỗi|that bai|failed|thất bại", alert.group(0), re.I)) or re.search(r"error|lỗi|that bai|failed|thất bại", " ".join(error_headings), re.I))


def _body_pairs(body, content_type):
    try:
        if "json" in (content_type or ""):
            obj = json.loads(body.decode("utf-8", "replace"))
            items = obj.items() if isinstance(obj, dict) else []
        else:
            items = urllib.parse.parse_qsl(body.decode("utf-8", "replace"), keep_blank_values=True)
    except ValueError:
        return []
    hidden = {"csrf", "_csrf", "csrf_token", "csrfmiddlewaretoken", "_token", "authenticity_token", "__requestverificationtoken", "requestverificationtoken", "session_nonce"}
    return sorted({hashlib.sha1(f"{k}={v}".encode("utf-8")).hexdigest()[:8] for k, v in items if str(k).lower() not in hidden})[:80]


def _near_dup_prior(method, url, pairs, path=MUTATION_LOG_PATH):
    if len(pairs) < 3 or not os.path.isfile(path):
        return False
    best = None
    best_rank = None
    with open(path, encoding="utf-8", errors="replace") as f:
        for row_index, line in enumerate(f):
            try:
                e = json.loads(line)
            except ValueError:
                continue
            prev = e.get("pairs") if isinstance(e, dict) else None
            if prev and e.get("method") == method and e.get("url") == url and e.get("ok") is True:
                old, new = set(prev), set(pairs)
                overlap = len(old & new) / max(len(old), len(new))
                diff_count = len(old ^ new)
                if diff_count == 0 or (overlap >= 0.8 and diff_count >= 1):
                    rank = (diff_count == 0, overlap, row_index)
                    if best_rank is not None and rank <= best_rank:
                        continue
                    best_rank = rank
                    best = {
                        "overlap": overlap,
                        "diff_count": diff_count,
                        "block": diff_count == 0 or (overlap >= 0.9 and max(len(old), len(new)) >= 6),
                        "response": str(e.get("response_preview") or "committed response recorded")[:120],
                    }
    return best


def _prior_response_snippet(method, url, payload_hash, path=MUTATION_LOG_PATH):
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                entry = json.loads(line)
                if isinstance(entry, dict) and entry.get("method") == method and entry.get("url") == url and entry.get("payload_hash") == payload_hash and entry.get("ok") is True:
                    return str(entry.get("response_preview") or entry.get("err_preview") or "committed response recorded")[:120]
    except (OSError, ValueError):
        pass
    return "committed response recorded"


def _has_prior_2xx_write(
    method: str, url: str, payload_hash: str, path: str = MUTATION_LOG_PATH
) -> bool:
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                try:
                    entry = json.loads(line)
                except (TypeError, ValueError):
                    continue
                status = entry.get("status") if isinstance(entry, dict) else None
                if (
                    isinstance(entry, dict)
                    and entry.get("method") == method.upper()
                    and entry.get("url") == url
                    and entry.get("payload_hash") == payload_hash
                    and entry.get("ok") is True
                    and isinstance(status, int)
                    and 200 <= status < 300
                ):
                    return True
    except OSError:
        pass
    return False


class CookieDict(dict):
    """Plain dict subclass supporting requests.CookieJar `.get_dict()` compatibility."""

    def get_dict(self) -> dict[str, str]:
        return dict(self)


class _SafeCookieRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, hdrs, newurl):
        new_req = super().redirect_request(req, fp, code, msg, hdrs, newurl)
        if new_req is not None:
            old_u = urllib.parse.urlsplit(req.full_url)
            new_u = urllib.parse.urlsplit(new_req.full_url)
            if (
                old_u.scheme.lower() != new_u.scheme.lower()
                or old_u.netloc.lower() != new_u.netloc.lower()
                or old_u.path != new_u.path
            ):
                new_req.headers.pop("Cookie", None)
                new_req.unredirected_hdrs.pop("Cookie", None)
        return new_req


def _is_binary_response(content_type: str, raw: bytes) -> bool:
    """True when the response is binary (PDF/zip/image/audio/video or known magic prefix)."""
    ct = (content_type or "").lower()
    if ct.startswith(
        (
            "application/pdf",
            "application/octet-stream",
            "application/zip",
            "application/vnd.",
            "image/",
            "audio/",
            "video/",
        )
    ):
        return True
    return raw.startswith((b"%PDF", b"PK\x03\x04", b"\x89PNG", b"\xff\xd8\xff"))


class HttpSession:
    """Stateful HTTP client keeping CookieJar across login/CSRF/POST/PUT/PATCH/DELETE steps."""

    def __init__(self, cookie: Any = None, base_url: str = "", cookies: Any = None) -> None:
        if cookie is None and cookies is not None:
            cookie = cookies
        self.cj = http.cookiejar.CookieJar()
        self.default_cookie: str | None = None
        self.base_url: str = self._normalize_base_url(base_url)
        self.opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(self.cj))
        if isinstance(cookie, HttpSession):
            for c in cookie.cj:
                self.cj.set_cookie(c)
            self.default_cookie = cookie.default_cookie
            if not self.base_url and cookie.base_url:
                self.base_url = cookie.base_url
        elif isinstance(cookie, (dict, http.cookiejar.CookieJar)):
            self.cookies = cookie
        else:
            self.default_cookie = self._clean_cookie(cookie)

    @property
    def cookies(self) -> CookieDict:
        """Return CookieJar + default_cookie entries as a CookieDict (dict with `.get_dict()`)."""
        out = CookieDict()
        if self.default_cookie:
            for part in self.default_cookie.split(";"):
                p = part.strip()
                if "=" in p:
                    k, v = p.split("=", 1)
                    out[k.strip()] = v.strip()
        for c in self.cj:
            out[c.name] = c.value
        return out

    @cookies.setter
    def cookies(self, value: Any) -> None:
        """Accept dict, CookieJar, or raw header string without AttributeError."""
        self.cj.clear()
        if isinstance(value, http.cookiejar.CookieJar):
            for c in value:
                self.cj.set_cookie(c)
            self.default_cookie = None
        elif isinstance(value, dict):
            domain = urllib.parse.urlsplit(self.base_url).hostname or "" if self.base_url else ""
            pairs = []
            for k, v in value.items():
                ks = str(k).strip()
                if not ks:
                    continue
                vs = str(v)
                pairs.append(f"{ks}={vs}")
                self.cj.set_cookie(
                    http.cookiejar.Cookie(
                        version=0, name=ks, value=vs, port=None, port_specified=False,
                        domain=domain, domain_specified=bool(domain), domain_initial_dot=False,
                        path="/", path_specified=True, secure=False, expires=None, discard=True,
                        comment=None, comment_url=None, rest={}, rfc2109=False,
                    )
                )
            self.default_cookie = "; ".join(pairs) or None
        elif isinstance(value, str):
            self.default_cookie = self._clean_cookie(value)
        elif value is None:
            self.default_cookie = None
        else:
            raise TypeError(f"HttpSession.cookies expects dict, CookieJar, str, or None (got {type(value).__name__})")

    @staticmethod
    def _normalize_base_url(url: str | None) -> str:
        raw = str(url or "").strip()
        if not raw:
            return ""
        parsed = urllib.parse.urlsplit(raw)
        if parsed.scheme in ("http", "https") and parsed.netloc:
            return f"{parsed.scheme}://{parsed.netloc}"
        return ""

    @staticmethod
    def _clean_cookie(cookie: str | None) -> str | None:
        if not cookie:
            return None
        ck = re.sub(r"^cookie\s*:\s*", "", cookie.strip(), flags=re.I).strip()
        return ck or None

    @classmethod
    def from_session(cls, path: str = "/app/.session", base_url: str = "") -> "HttpSession":
        """Alias for `from_session_file` (models often guess this name)."""
        return cls.from_session_file(path, base_url=base_url)

    @staticmethod
    def _load_cached_base_url() -> str:
        cache_p = "/tmp/work/cache/http_base_url.txt"
        try:
            if os.path.isfile(cache_p):
                with open(cache_p, "r", encoding="utf-8", errors="replace") as f:
                    return HttpSession._normalize_base_url(f.read().strip())
        except OSError:
            pass
        return ""

    @staticmethod
    def _save_cached_base_url(base_url: str) -> None:
        norm = HttpSession._normalize_base_url(base_url)
        if not norm:
            return
        cache_dir = "/tmp/work/cache"
        cache_p = os.path.join(cache_dir, "http_base_url.txt")
        try:
            os.makedirs(cache_dir, exist_ok=True)
            fd, tmp_p = tempfile.mkstemp(prefix=".burl_", suffix=".tmp", dir=cache_dir)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(norm)
            os.replace(tmp_p, cache_p)
        except OSError:
            pass

    @classmethod
    def from_session_file(cls, path: str = "/app/.session", base_url: str = "") -> "HttpSession":
        """Create a session pre-loaded with cookie (and optional base_url) from `/app/.session`."""
        ck = ""
        found_base = str(base_url or "").strip()
        if os.path.isfile(path):
            with open(path, "r", encoding="utf-8", errors="replace") as f:
                raw = f.read().strip()
            if raw.startswith("{"):
                try:
                    data = json.loads(raw)
                    if isinstance(data, dict):
                        ck = str(data.get("cookie") or data.get("cookies") or "").strip()
                        if not found_base:
                            found_base = str(data.get("base_url") or data.get("origin") or data.get("url") or "").strip()
                except ValueError:
                    ck = raw
            else:
                ck_parts: list[str] = []
                for ln in raw.splitlines():
                    s = ln.strip()
                    if not s:
                        continue
                    m_url = re.match(r"^(?:base_url|url|origin)\s*[:=]\s*(https?://\S+)$", s, flags=re.I)
                    if m_url and not found_base:
                        found_base = m_url.group(1)
                    elif re.match(r"^https?://\S+$", s, flags=re.I) and not found_base:
                        found_base = s
                    else:
                        ck_parts.append(s)
                ck = "; ".join(ck_parts)
        if not cls._normalize_base_url(found_base):
            env_url = os.environ.get("APP_URL") or os.environ.get("BASE_URL") or ""
            found_base = cls._normalize_base_url(env_url) or cls._load_cached_base_url()
        return cls(cookie=ck or None, base_url=found_base)

    def _resolve_url(self, url: str) -> str:
        raw = str(url or "").strip()
        parsed = urllib.parse.urlsplit(raw)
        if parsed.scheme in ("http", "https") and parsed.netloc:
            norm = f"{parsed.scheme}://{parsed.netloc}"
            if not self.base_url:
                self.base_url = norm
            self._save_cached_base_url(norm)
            return raw
        if parsed.scheme:
            return raw
        if not self.base_url:
            raise ValueError(
                f"HttpSession received relative URL {url!r} with empty base_url. "
                "Pass an absolute http(s):// URL once first or initialize HttpSession(base_url=...)."
            )
        return urllib.parse.urljoin(self.base_url.rstrip("/") + "/", raw)

    @staticmethod
    def _build_url(url: str, params: dict[str, Any] | None = None) -> str:
        parsed = urllib.parse.urlsplit(url)
        path = urllib.parse.quote(parsed.path, safe="/%:@!$&'()*+,;=-._~")
        if params:
            qs = dict(urllib.parse.parse_qsl(parsed.query, keep_blank_values=True))
            for k, v in params.items():
                if v is not None:
                    qs[str(k)] = str(v)
            query = urllib.parse.urlencode(qs)
        else:
            query = urllib.parse.quote(parsed.query, safe="=&+%:@!$'()*,;/-._~")
        return urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, path, query, parsed.fragment))

    def _merge_cookie_header(self, url: str, base_cookie: str | None) -> str | None:
        merged: dict[str, str] = {}
        if base_cookie:
            for part in base_cookie.split(";"):
                p = part.strip()
                if "=" in p:
                    k, v = p.split("=", 1)
                    merged[k.strip()] = v.strip()
        if url and len(self.cj) > 0:
            dummy = urllib.request.Request(url)
            self.cj.add_cookie_header(dummy)
            cj_hdr = dummy.get_header("Cookie")
            if cj_hdr:
                for part in cj_hdr.split(";"):
                    p = part.strip()
                    if "=" in p:
                        k, v = p.split("=", 1)
                        merged[k.strip()] = v.strip()
        if not merged:
            return None
        return "; ".join(f"{k}={v}" for k, v in merged.items())

    def _build_headers(
        self,
        url: str,
        extra: dict[str, str] | None = None,
        referer: str | None = None,
        cookie: str | None = None,
        content_type: str | None = None,
    ) -> dict[str, str]:
        hdr: dict[str, str] = {}
        lower_map: dict[str, str] = {}

        def _set(k: str, v: str) -> None:
            lk = k.lower()
            if lk in lower_map:
                hdr.pop(lower_map[lk], None)
            lower_map[lk] = k
            hdr[k] = v

        if content_type:
            _set("Content-Type", content_type)
        if referer:
            _set("Referer", referer)
        if extra:
            for k, v in extra.items():
                _set(k, v)
        explicit_ck = hdr.pop(lower_map.pop("cookie"), None) if "cookie" in lower_map else None
        base_ck = self._clean_cookie(cookie) or self._clean_cookie(explicit_ck) or self.default_cookie
        merged_ck = self._merge_cookie_header(url, base_ck)
        if merged_ck:
            _set("Cookie", merged_ck)
        return hdr

    @staticmethod
    def _decode_body(txt: str, parse_json: bool, *, url: str = "", status: int = 0) -> Any:
        if not parse_json:
            return txt
        try:
            return json.loads(txt)
        except ValueError:
            snip = re.sub(r"\s+", " ", (txt or "").strip())[:140]
            sys.stderr.write(
                f"[vnpt_kit WARN] Expected JSON from {url or 'response'} (status={status}), got non-JSON text: {snip!r}\n"
            )
            return txt

    def _send(
        self,
        method: str,
        url: str,
        body: bytes | None = None,
        content_type: str | None = None,
        params: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        referer: str | None = None,
        cookie: str | None = None,
        timeout: int = 20,
        parse_json: bool = False,
        allow_duplicate: bool = False,
    ) -> tuple[int, Any]:
        m = method.upper()
        resolved_url = self._resolve_url(url)
        full_url = self._build_url(resolved_url, params)
        if m in ("POST", "PUT", "PATCH") and body and not allow_duplicate:
            payload_hash = hashlib.sha256(body).hexdigest()[:16]
            if _has_prior_2xx_write(m, full_url, payload_hash):
                snippet = _prior_response_snippet(m, full_url, payload_hash)
                print(f"[vnpt_kit INFO] IDEMPOTENT_SKIP {m} {full_url} (already committed: {snippet!r}); pass allow_duplicate=True to send again", file=sys.stderr)
                return (200, {"idempotent_skip": True}) if parse_json else (200, '{"idempotent_skip": true}')
        pairs = _body_pairs(body, content_type) if (m in ("POST", "PUT", "PATCH") and body) else []
        prior = _near_dup_prior(m, full_url, pairs) if pairs and m != "DELETE" and not allow_duplicate else None
        if prior and prior["diff_count"] == 0:
            print(f"[vnpt_kit INFO] IDEMPOTENT_SKIP {m} {full_url} (already committed: {prior['response']!r}); pass allow_duplicate=True to send again", file=sys.stderr)
            return (200, {"idempotent_skip": True}) if parse_json else (200, '{"idempotent_skip": true}')
        if prior and prior["block"]:
            print(f"[vnpt_kit WARN] NEAR_DUPLICATE_SKIP {m} {full_url} (overlap={prior['overlap']:.0%}, differing pairs={prior['diff_count']}); pass allow_duplicate=True to send again", file=sys.stderr)
            return (409, {"near_duplicate_skip": True}) if parse_json else (409, '{"near_duplicate_skip": true}')
        if prior:
            print(f"[vnpt_kit WARN] NEAR_DUP_WARN {m} {full_url} (overlap={prior['overlap']:.0%}, differing pairs={prior['diff_count']}); write will proceed", file=sys.stderr)
        hdr = self._build_headers(full_url, extra=headers, referer=referer, cookie=cookie, content_type=content_type)
        req = urllib.request.Request(full_url, data=body, headers=hdr, method=m)
        try:
            with self.opener.open(req, timeout=timeout) as resp:
                raw = resp.read() if m != "HEAD" else b""
                txt = raw.decode("utf-8", "replace")
                if m == "GET" and not parse_json:
                    if _is_binary_response(resp.headers.get("Content-Type", ""), raw):
                        print(
                            f"[vnpt_kit WARN] Binary GET response ({resp.headers.get('Content-Type','')}) for {full_url} "
                            "decoded via utf-8-replace; use s.get_bytes(url) or s.download(url, dest) instead of s.get().",
                            file=sys.stderr,
                        )
                    else:
                        _note_pager(full_url, txt)
                suspected_login_html = (
                    200 <= resp.status < 300
                    and _looks_login_auth_html(txt, resp.headers.get("Content-Type", ""))
                )
                if suspected_login_html:
                    print(
                        f"[vnpt_kit WARN] HTTP {resp.status} returned an HTML login/auth form for {full_url}; "
                        "the write is not confirmed. Check session cookie and read back the target.",
                        file=sys.stderr,
                    )
                _record_mutation(
                    m,
                    full_url,
                    resp.status,
                    body,
                    txt,
                    pairs=pairs,
                    suspected_login_html=suspected_login_html,
                )
                return resp.status, self._decode_body(txt, parse_json, url=full_url, status=resp.status)
        except urllib.error.HTTPError as e:
            txt = "" if m == "HEAD" else e.read().decode("utf-8", "replace")
            _record_mutation(m, full_url, e.code, body, txt, pairs=pairs)
            return e.code, self._decode_body(txt, parse_json, url=full_url, status=e.code)
        except Exception as e:
            _record_mutation(m, full_url, 0, body, repr(e), pairs=pairs)
            raise

    def get(
        self,
        url: str,
        params: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        referer: str | None = None,
        cookie: str | None = None,
        timeout: int = 20,
    ) -> tuple[int, str]:
        return self._send("GET", url, params=params, headers=headers, referer=referer, cookie=cookie, timeout=timeout)

    def head(
        self,
        url: str,
        params: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        cookie: str | None = None,
        timeout: int = 20,
    ) -> tuple[int, str]:
        return self._send("HEAD", url, params=params, headers=headers, cookie=cookie, timeout=timeout)

    def get_json(
        self,
        url: str,
        params: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        cookie: str | None = None,
        timeout: int = 20,
    ) -> tuple[int, Any]:
        return self._send("GET", url, params=params, headers=headers, cookie=cookie, timeout=timeout, parse_json=True)

    def get_bytes(
        self,
        url: str,
        params: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        referer: str | None = None,
        cookie: str | None = None,
        timeout: int = 20,
    ) -> tuple[int, bytes]:
        """GET returning raw bytes (never UTF-8 decoded). On HTTPError return (e.code, e.read())."""
        m = "GET"
        resolved_url = self._resolve_url(url)
        full_url = self._build_url(resolved_url, params)
        hdr = self._build_headers(full_url, extra=headers, referer=referer, cookie=cookie)
        req = urllib.request.Request(full_url, headers=hdr, method=m)
        try:
            with self.opener.open(req, timeout=timeout) as resp:
                raw = resp.read()
                _record_mutation(m, full_url, resp.status, None, f"bytes={len(raw)}", pairs=[])
                return resp.status, raw
        except urllib.error.HTTPError as e:
            raw = e.read()
            _record_mutation(m, full_url, e.code, None, f"bytes={len(raw)}", pairs=[])
            return e.code, raw

    def download(
        self,
        url: str,
        dest: str,
        params: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        referer: str | None = None,
        cookie: str | None = None,
        timeout: int = 20,
    ) -> tuple[int, str]:
        """GET and save raw bytes atomically to `dest`; returns (status, dest) or (status, "")."""
        status, raw = self.get_bytes(
            url, params=params, headers=headers, referer=referer, cookie=cookie, timeout=timeout
        )
        if 200 <= status < 300:
            d = os.path.dirname(os.path.abspath(dest))
            os.makedirs(d, exist_ok=True)
            fd, tmp_path = tempfile.mkstemp(dir=d)
            try:
                with os.fdopen(fd, "wb") as f:
                    f.write(raw)
                os.replace(tmp_path, dest)
            except Exception:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass
                raise
            return status, dest
        print(f"[vnpt_kit WARN] download {url} -> status={status}; not writing {dest!r}", file=sys.stderr)
        return status, ""

    def post_form(
        self,
        url: str,
        data: dict[str, Any],
        referer: str | None = None,
        headers: dict[str, str] | None = None,
        params: dict[str, Any] | None = None,
        timeout: int = 20,
        cookie: str | None = None,
        allow_duplicate: bool = False,
    ) -> tuple[int, str]:
        body = urllib.parse.urlencode(data, doseq=True).encode("utf-8")
        return self._send(
            "POST",
            url,
            body=body,
            content_type="application/x-www-form-urlencoded",
            params=params,
            headers=headers,
            referer=referer,
            cookie=cookie,
            timeout=timeout,
            allow_duplicate=allow_duplicate,
        )

    def post_json(
        self,
        url: str,
        payload: Any,
        headers: dict[str, str] | None = None,
        referer: str | None = None,
        params: dict[str, Any] | None = None,
        cookie: str | None = None,
        timeout: int = 20,
        allow_duplicate: bool = False,
    ) -> tuple[int, Any]:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        return self._send(
            "POST",
            url,
            body=body,
            content_type="application/json",
            params=params,
            headers=headers,
            referer=referer,
            cookie=cookie,
            timeout=timeout,
            parse_json=True,
            allow_duplicate=allow_duplicate,
        )

    def post(
        self,
        url: str,
        data: dict[str, Any] | None = None,
        json: Any = None,
        headers: dict[str, str] | None = None,
        referer: str | None = None,
        params: dict[str, Any] | None = None,
        cookie: str | None = None,
        timeout: int = 20,
        allow_duplicate: bool = False,
    ) -> tuple[int, Any]:
        """Dispatch POST like requests.Session.post (json -> post_json, data -> post_form)."""
        if json is not None:
            return self.post_json(url, json, headers=headers, referer=referer, params=params, cookie=cookie, timeout=timeout, allow_duplicate=allow_duplicate)
        return self.post_form(url, data or {}, referer=referer, headers=headers, params=params, timeout=timeout, cookie=cookie, allow_duplicate=allow_duplicate)

    def _mutate_dispatch(
        self,
        method: str,
        url: str,
        data: dict[str, Any] | None = None,
        json_payload: Any = None,
        headers: dict[str, str] | None = None,
        referer: str | None = None,
        params: dict[str, Any] | None = None,
        cookie: str | None = None,
        timeout: int = 20,
        allow_duplicate: bool = False,
    ) -> tuple[int, Any]:
        if json_payload is not None:
            body = json.dumps(json_payload, ensure_ascii=False).encode("utf-8")
            return self._send(
                method,
                url,
                body=body,
                content_type="application/json",
                params=params,
                headers=headers,
                referer=referer,
                cookie=cookie,
                timeout=timeout,
                parse_json=True,
                allow_duplicate=allow_duplicate,
            )
        if data is not None:
            body = urllib.parse.urlencode(data, doseq=True).encode("utf-8")
            return self._send(
                method,
                url,
                body=body,
                content_type="application/x-www-form-urlencoded",
                params=params,
                headers=headers,
                referer=referer,
                cookie=cookie,
                timeout=timeout,
                allow_duplicate=allow_duplicate,
            )
        return self._send(method, url, params=params, headers=headers, referer=referer, cookie=cookie, timeout=timeout, allow_duplicate=allow_duplicate)

    def put(
        self,
        url: str,
        data: dict[str, Any] | None = None,
        json: Any = None,
        headers: dict[str, str] | None = None,
        referer: str | None = None,
        params: dict[str, Any] | None = None,
        cookie: str | None = None,
        timeout: int = 20,
        allow_duplicate: bool = False,
    ) -> tuple[int, Any]:
        return self._mutate_dispatch("PUT", url, data=data, json_payload=json, headers=headers, referer=referer, params=params, cookie=cookie, timeout=timeout, allow_duplicate=allow_duplicate)

    def put_json(
        self,
        url: str,
        payload: Any,
        headers: dict[str, str] | None = None,
        referer: str | None = None,
        params: dict[str, Any] | None = None,
        cookie: str | None = None,
        timeout: int = 20,
        allow_duplicate: bool = False,
    ) -> tuple[int, Any]:
        return self.put(url, json=payload, headers=headers, referer=referer, params=params, cookie=cookie, timeout=timeout, allow_duplicate=allow_duplicate)

    def patch(
        self,
        url: str,
        data: dict[str, Any] | None = None,
        json: Any = None,
        headers: dict[str, str] | None = None,
        referer: str | None = None,
        params: dict[str, Any] | None = None,
        cookie: str | None = None,
        timeout: int = 20,
        allow_duplicate: bool = False,
    ) -> tuple[int, Any]:
        return self._mutate_dispatch("PATCH", url, data=data, json_payload=json, headers=headers, referer=referer, params=params, cookie=cookie, timeout=timeout, allow_duplicate=allow_duplicate)

    def patch_json(
        self,
        url: str,
        payload: Any,
        headers: dict[str, str] | None = None,
        referer: str | None = None,
        params: dict[str, Any] | None = None,
        cookie: str | None = None,
        timeout: int = 20,
        allow_duplicate: bool = False,
    ) -> tuple[int, Any]:
        return self.patch(url, json=payload, headers=headers, referer=referer, params=params, cookie=cookie, timeout=timeout, allow_duplicate=allow_duplicate)

    def delete(
        self,
        url: str,
        data: dict[str, Any] | None = None,
        json: Any = None,
        headers: dict[str, str] | None = None,
        referer: str | None = None,
        params: dict[str, Any] | None = None,
        cookie: str | None = None,
        timeout: int = 20,
        allow_duplicate: bool = False,
    ) -> tuple[int, Any]:
        return self._mutate_dispatch("DELETE", url, data=data, json_payload=json, headers=headers, referer=referer, params=params, cookie=cookie, timeout=timeout, allow_duplicate=allow_duplicate)

    def delete_json(
        self,
        url: str,
        payload: Any = None,
        headers: dict[str, str] | None = None,
        referer: str | None = None,
        params: dict[str, Any] | None = None,
        cookie: str | None = None,
        timeout: int = 20,
        allow_duplicate: bool = False,
    ) -> tuple[int, Any]:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
        return self._send(
            "DELETE",
            url,
            body=body,
            content_type="application/json" if body is not None else None,
            params=params,
            headers=headers,
            referer=referer,
            cookie=cookie,
            timeout=timeout,
            parse_json=True,
            allow_duplicate=allow_duplicate,
        )

    @staticmethod
    def http_forms(html_text: str) -> list[dict[str, Any]]:
        """Delegate to module-level http_forms(html_text)."""
        return http_forms(html_text)

    @staticmethod
    def discover_write_endpoints(text: str) -> list[dict[str, str]]:
        """Delegate to module-level discover_write_endpoints(text)."""
        return discover_write_endpoints(text)

    @staticmethod
    def extract_tables(html_text: str) -> list[list[dict[str, str]]]:
        """Delegate to module-level extract_tables(html_text)."""
        return extract_tables(html_text)

    def get_many(
        self,
        urls: list[str],
        max_workers: int = 6,
        timeout: int = 15,
        headers: dict[str, str] | None = None,
    ) -> list[tuple[int, str]]:
        """Fetch multiple URLs concurrently using a thread-safe Cookie header snapshot."""
        if not urls:
            return []
        from concurrent.futures import ThreadPoolExecutor

        resolved = [self._resolve_url(u) for u in urls]
        # Snapshot headers per URL on the calling thread and strip Cookie on cross-origin/path redirects.
        req_specs = [
            (u, self._build_headers(u, extra=headers, cookie=self._merge_cookie_header(u, self.default_cookie)))
            for u in resolved
        ]
        workers = max(1, min(int(max_workers or 6), 12, len(req_specs)))

        opener = urllib.request.build_opener(_SafeCookieRedirect())

        def _fetch_one(spec: tuple[str, dict[str, str]]) -> tuple[int, str]:
            target, req_hdr = spec
            req = urllib.request.Request(target, headers=req_hdr, method="GET")
            try:
                with opener.open(req, timeout=timeout) as resp:
                    return int(getattr(resp, "status", 200)), resp.read().decode("utf-8", errors="replace")
            except urllib.error.HTTPError as e:
                body = e.read().decode("utf-8", errors="replace") if getattr(e, "fp", None) else str(e)
                return int(e.code), body
            except Exception as e:
                return 0, f"[ERR] {e}"

        with ThreadPoolExecutor(max_workers=workers) as ex:
            return list(ex.map(_fetch_one, req_specs))

    def post_many(
        self,
        requests_spec: list[dict[str, Any]],
        max_workers: int = 4,
        timeout: int = 20,
        headers: dict[str, str] | None = None,
        allow_duplicate: bool = False,
    ) -> list[tuple[int, str]]:
        """Send ordered concurrent POST/PUT/PATCH/DELETE requests and log every result."""
        if not requests_spec:
            return []
        from concurrent.futures import ThreadPoolExecutor

        req_specs: list[tuple[str, str, bytes | None, dict[str, str]]] = []
        for spec in requests_spec:
            method = str(spec.get("method") or "POST").upper()
            if method not in ("POST", "PUT", "PATCH", "DELETE"):
                raise ValueError(f"Unsupported post_many method: {method}")
            target = self._build_url(self._resolve_url(str(spec["url"])), spec.get("params"))
            body: bytes | None = None
            content_type: str | None = None
            if spec.get("json") is not None:
                body = json.dumps(spec["json"], ensure_ascii=False).encode("utf-8")
                content_type = "application/json"
            elif spec.get("data") is not None:
                body = urllib.parse.urlencode(spec["data"], doseq=True).encode("utf-8")
                content_type = "application/x-www-form-urlencoded"
            extra_headers = dict(headers or {})
            extra_headers.update(spec.get("headers") or {})
            req_headers = self._build_headers(
                target,
                extra=extra_headers,
                referer=spec.get("referer"),
                cookie=spec.get("cookie"),
                content_type=content_type,
            )
            req_specs.append((method, target, body, req_headers))

        workers = max(1, min(int(max_workers or 4), 8, len(req_specs)))
        opener = urllib.request.build_opener(_SafeCookieRedirect())

        def _send_one(
            spec: tuple[str, str, bytes | None, dict[str, str]],
        ) -> tuple[tuple[int, str], urllib.request.Request, list[str]]:
            method, target, body, req_headers = spec
            ct_hdr = next((str(v) for k, v in req_headers.items() if k.lower() == "content-type"), "")
            pairs = _body_pairs(body, ct_hdr) if (method in ("POST", "PUT", "PATCH") and body) else []
            if method in ("POST", "PUT", "PATCH") and body and not allow_duplicate:
                payload_hash = hashlib.sha256(body).hexdigest()[:16]
                if _has_prior_2xx_write(method, target, payload_hash):
                    snippet = _prior_response_snippet(method, target, payload_hash)
                    print(f"[vnpt_kit INFO] IDEMPOTENT_SKIP {method} {target} (already committed: {snippet!r}); pass allow_duplicate=True to send again", file=sys.stderr)
                    req = urllib.request.Request(target, headers=req_headers, method=method)
                    return (200, '{"idempotent_skip": true}'), req, []
                prior = _near_dup_prior(method, target, pairs) if pairs and method != "DELETE" else None
                if prior and prior["diff_count"] == 0:
                    print(f"[vnpt_kit INFO] IDEMPOTENT_SKIP {method} {target} (already committed: {prior['response']!r}); pass allow_duplicate=True to send again", file=sys.stderr)
                    req = urllib.request.Request(target, headers=req_headers, method=method)
                    return (200, '{"idempotent_skip": true}'), req, []
                if prior and prior["block"]:
                    print(f"[vnpt_kit WARN] NEAR_DUPLICATE_SKIP {method} {target} (overlap={prior['overlap']:.0%}, differing pairs={prior['diff_count']}); pass allow_duplicate=True to send again", file=sys.stderr)
                    req = urllib.request.Request(target, headers=req_headers, method=method)
                    return (409, '{"near_duplicate_skip": true}'), req, []
                if prior:
                    print(f"[vnpt_kit WARN] NEAR_DUP_WARN {method} {target} (overlap={prior['overlap']:.0%}, differing pairs={prior['diff_count']}); write will proceed", file=sys.stderr)
            req = urllib.request.Request(target, data=body, headers=req_headers, method=method)
            try:
                with opener.open(req, timeout=timeout) as resp:
                    status = int(getattr(resp, "status", 200))
                    text = resp.read().decode("utf-8", errors="replace")
                    _record_mutation(method, target, status, body, text, pairs=pairs)
                    return (status, text), req, list(resp.headers.get_all("Set-Cookie", []))
            except urllib.error.HTTPError as e:
                text = e.read().decode("utf-8", errors="replace") if getattr(e, "fp", None) else str(e)
                _record_mutation(method, target, int(e.code), body, text, pairs=pairs)
                return (int(e.code), text), req, list(e.headers.get_all("Set-Cookie", []))
            except Exception as e:
                _record_mutation(method, target, 0, body, repr(e), pairs=pairs)
                return (0, f"[ERR] {e}"), req, []

        first = _send_one(req_specs[0])
        first_status = first[0][0]
        # Fail-fast only on method/media/endpoint-unsupported errors (not 404, which may be item-specific).
        if first_status in (405, 415, 501) and len(req_specs) > 1:
            print(
                f"[vnpt_kit WARN] post_many fail-fast: first item returned status={first_status} on {req_specs[0][1]}; "
                f"skipping remaining {len(req_specs) - 1} items",
                file=sys.stderr,
            )
            skipped = [
                ((0, '{"skipped_fail_fast": true}'), urllib.request.Request(sp[1], headers=sp[3], method=sp[0]), [])
                for sp in req_specs[1:]
            ]
            completed = [first, *skipped]
        else:
            with ThreadPoolExecutor(max_workers=workers) as ex:
                completed = [first, *list(ex.map(_send_one, req_specs[1:]))]
        import email.message

        class _CookieResponse:
            def __init__(self, headers: email.message.Message) -> None:
                self._headers = headers

            def info(self) -> email.message.Message:
                return self._headers

        for (_, request, cookie_headers) in completed:
            if cookie_headers:
                response_headers = email.message.Message()
                for value in cookie_headers:
                    response_headers.add_header("Set-Cookie", value)
                self.cj.extract_cookies(_CookieResponse(response_headers), request)
        return [result for result, _, _ in completed]

    def get_all_pages(
        self,
        url: str,
        items_key: str = "items",
        limit: int = 100,
        max_pages: int = 100,
        params: dict[str, Any] | None = None,
        timeout: int = 20,
    ) -> tuple[int, list[Any]]:
        """Auto-fetch all pages (supports raw arrays, nextOffset, next_cursor, hasMore, offset/page/total, next)."""
        base_url = self._build_url(url, params)
        parsed = urllib.parse.urlsplit(base_url)
        init_qs = dict(urllib.parse.parse_qsl(parsed.query, keep_blank_values=True))

        def _with_params(updates: dict[str, Any]) -> str:
            qs = dict(init_qs)
            for k, v in updates.items():
                qs[str(k)] = str(v)
            return urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, parsed.path, urllib.parse.urlencode(qs), parsed.fragment))

        eff_limit = int(init_qs["limit"]) if init_qs.get("limit", "").isdigit() else int(limit)
        offset = int(init_qs["offset"]) if init_qs.get("offset", "").isdigit() else 0
        page = int(init_qs["page"]) if init_qs.get("page", "").isdigit() else 1

        next_url: str | None = base_url if "limit" in init_qs else _with_params({"limit": eff_limit})
        all_items: list[Any] = []
        seen_urls: set[str] = set()
        prev_batch: list[Any] | None = None
        last_status = 0

        for page_num in range(1, max_pages + 1):
            if not next_url or next_url in seen_urls:
                break
            seen_urls.add(next_url)
            st, data = self.get_json(next_url, timeout=timeout)
            last_status = st
            if st >= 400 or isinstance(data, str) or data is None:
                if page_num > 1:
                    print(
                        f"[vnpt_kit WARN] get_all_pages stopped at page {page_num} ({next_url}): "
                        f"status={st} err={str(data)[:200]}",
                        file=sys.stderr,
                    )
                return st, all_items
            if isinstance(data, list):
                if not data or (prev_batch is not None and data == prev_batch):
                    break
                all_items.extend(data)
                prev_batch = data
                if len(data) < eff_limit:
                    break
                if "page" in init_qs:
                    page += 1
                    next_url = _with_params({"limit": eff_limit, "page": page})
                else:
                    offset += len(data)
                    next_url = _with_params({"limit": eff_limit, "offset": offset})
                continue
            if not isinstance(data, dict):
                break
            batch = data.get(items_key)
            if not isinstance(batch, list):
                for alt_key in ("items", "data", "results", "rows"):
                    if isinstance(data.get(alt_key), list):
                        batch = data[alt_key]
                        break
            if not isinstance(batch, list) or not batch:
                break
            all_items.extend(batch)
            total = data.get("total")
            has_more = data.get("hasMore") is True or data.get("has_more") is True
            next_cursor = data.get("next_cursor") if data.get("next_cursor") not in (None, "") else data.get("nextCursor")
            if data.get("nextOffset") is not None:
                no = int(data["nextOffset"])
                if no <= offset:
                    break
                offset = no
                next_url = _with_params({"limit": eff_limit, "offset": offset})
            elif next_cursor not in (None, ""):
                cursor_key = "next_cursor" if "next_cursor" in init_qs else ("nextCursor" if "nextCursor" in init_qs else "cursor")
                next_url = _with_params({"limit": eff_limit, cursor_key: str(next_cursor)})
            elif isinstance(data.get("next"), str) and data["next"].strip():
                next_url = urllib.parse.urljoin(next_url, data["next"].strip())
            elif (total is not None and len(all_items) < int(total)) or has_more or (total is None and len(batch) >= eff_limit):
                if "page" in data or "page" in init_qs:
                    page += 1
                    next_url = _with_params({"limit": eff_limit, "page": page})
                else:
                    offset += len(batch)
                    next_url = _with_params({"limit": eff_limit, "offset": offset})
            else:
                break
            if total is not None and len(all_items) >= int(total):
                break
        if next_url and len(seen_urls) >= max_pages and not (total is not None and len(all_items) >= int(total)):
            print(f"[vnpt_kit WARN] get_all_pages truncated at max_pages={max_pages}; result may be partial ({len(all_items)} items fetched).", file=sys.stderr)
        return last_status, all_items


def _resolve_session(session: Any = None, cookie: Any = None) -> HttpSession:
    if isinstance(session, HttpSession):
        return session
    if session is not None:
        return HttpSession(cookie=session)
    if cookie is not None:
        return HttpSession(cookie=cookie)
    return HttpSession.from_session_file("/app/.session")


def http_get(
    url: str,
    cookie: Any = None,
    params: dict[str, Any] | None = None,
    timeout: int = 20,
    *,
    headers: dict[str, str] | None = None,
    session: Any = None,
) -> tuple[int, str]:
    """Perform an HTTP GET returning (status_code, body_text), reusing session or /app/.session."""
    sess = _resolve_session(session=session, cookie=cookie)
    return sess.get(url, params=params, headers=headers, timeout=timeout)


def get_json(
    url: str,
    params: dict[str, Any] | None = None,
    timeout: int = 20,
    *,
    headers: dict[str, str] | None = None,
    session: Any = None,
    cookie: Any = None,
) -> tuple[int, Any]:
    """Shortcut using session or /app/.session cookie file to GET JSON."""
    return _resolve_session(session=session, cookie=cookie).get_json(url, params=params, headers=headers, timeout=timeout)


def post_json(
    url: str,
    payload: Any,
    headers: dict[str, str] | None = None,
    timeout: int = 20,
    *,
    session: Any = None,
    cookie: Any = None,
) -> tuple[int, Any]:
    """Shortcut using session or /app/.session cookie file to POST JSON."""
    return _resolve_session(session=session, cookie=cookie).post_json(url, payload, headers=headers, timeout=timeout)


def post_form(
    url: str,
    data: dict[str, Any],
    referer: str | None = None,
    timeout: int = 20,
    *,
    headers: dict[str, str] | None = None,
    session: Any = None,
    cookie: Any = None,
) -> tuple[int, str]:
    """Shortcut using session or /app/.session cookie file to POST form data."""
    return _resolve_session(session=session, cookie=cookie).post_form(url, data, referer=referer, headers=headers, timeout=timeout)


http_get_json = get_json
http_post_json = post_json
http_post_form = post_form


def get_all_pages(
    url: str,
    items_key: str = "items",
    limit: int = 100,
    max_pages: int = 100,
    params: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
    cookie: str | None = None,
    timeout: int = 20,
) -> tuple[int, list[Any]]:
    """Shortcut using /app/.session cookie file (or explicit cookie) to auto-fetch all pages."""
    sess = HttpSession(cookie=cookie) if cookie is not None else HttpSession.from_session_file("/app/.session")
    if headers:
        _orig_get_json = sess.get_json

        def _get_json_hdr(u: str, params: dict[str, Any] | None = None, timeout: int = 20) -> tuple[int, Any]:
            return _orig_get_json(u, params=params, headers=headers, timeout=timeout)

        sess.get_json = _get_json_hdr  # type: ignore[method-assign]
    return sess.get_all_pages(
        url,
        items_key=items_key,
        limit=limit,
        max_pages=max_pages,
        params=params,
        timeout=timeout,
    )


def read_file(path: str, sheet: str | None = None) -> Any:
    """Unified stdlib reader for common document/data formats (non-image)."""
    ext = os.path.splitext(path)[1].lower()
    if ext in (".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif"):
        raise ValueError("Ảnh không đọc qua vnpt_kit.read_file; hãy dùng công cụ read_file(path=...) hoặc view_image.")
    if ext == ".pdf":
        return read_pdf(path)
    if ext == ".docx":
        return read_docx(path)
    if ext in (".xlsx", ".xls"):
        return read_table(path, sheet=sheet)
    if ext == ".xml":
        return read_xml(path)
    if ext == ".json":
        return read_json(path)
    with open(path, "rb") as fb:
        raw_bytes = fb.read()
    txt_dec, _enc_used = decode_vn_bytes(raw_bytes)
    return txt_dec


_STATE_CACHE_DIR = "/tmp/work/cache"
_STATE_TOP_KEYS = ("plan", "checklist")


def _state_path(key: str) -> str:
    safe_key = re.sub(r"[^A-Za-z0-9._-]+", "_", str(key or "").strip()).strip("._") or "state"
    base = "/tmp/work" if safe_key in _STATE_TOP_KEYS else _STATE_CACHE_DIR
    return os.path.join(base, f"{safe_key}.json")


def save_state(key: str, obj: Any) -> str:
    """Atomically write JSON state to its stable work or cache path."""
    dest = _state_path(key)
    d = os.path.dirname(dest)
    os.makedirs(d, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".state_", suffix=".tmp", dir=d)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(obj, f, ensure_ascii=False, indent=2)
        os.replace(tmp_path, dest)
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise
    return dest


def load_state(key: str, default: Any = None) -> Any:
    """Load JSON state, including the prior cache location for compatibility."""
    dest = _state_path(key)
    if not os.path.isfile(dest):
        legacy = os.path.join(_STATE_CACHE_DIR, os.path.basename(dest))
        if not os.path.isfile(legacy):
            return default
        dest = legacy
    with open(dest, "r", encoding="utf-8") as f:
        return json.load(f)


def load_session(path: str = "/app/.session", base_url: str = "") -> HttpSession:
    """Shortcut returning `HttpSession.from_session_file(path, base_url=base_url)`."""
    return HttpSession.from_session_file(path, base_url=base_url)


def enum_of(rows, field):
    return sorted({str(r.get(field)) for r in rows if isinstance(r, dict) and r.get(field) is not None})


def assert_enum(rows, field, literal):
    seen = enum_of(rows, field)
    if str(literal) not in seen:
        import difflib
        raise ValueError(f"assert_enum: {literal!r} not in observed {field}={seen}; closest={difflib.get_close_matches(str(literal), seen, 1, 0.6)}")
    return literal


def _match(live, want):
    return all(live.get(k) == v for k, v in want.items()) if isinstance(want, dict) and isinstance(live, dict) else live == want


def save_plan(name, rows):
    rows = list(rows)
    bad = [r for r in rows if not isinstance(r, dict) or "id" not in r or ("skip" not in r and r.get("action") != "skip" and ("baseline" not in r or "target" not in r))]
    if bad:
        raise ValueError(f"save_plan: each row needs id + (baseline,target | skip=reason): {bad[:2]}")
    safe_key = re.sub(r"[^A-Za-z0-9._-]+", "_", str(name or "").strip()).strip("._") or "state"
    items = []
    for row in rows:
        item = dict(row)
        if "status" not in item:
            item["status"] = "skip" if item.get("skip") or item.get("action") == "skip" else "pending"
        items.append(item)
    path = os.path.join(_PLAN_WORK_DIR, safe_key + ".json")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    _plan_progress_save(path, {"_vnpt_plan": True, "key": safe_key, "items": items})
    return path


def _plan_progress_save(path, plan):
    d = os.path.dirname(path)
    fd, tmp_path = tempfile.mkstemp(prefix=".plan_", suffix=".tmp", dir=d)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(plan, f, ensure_ascii=False, indent=2)
        os.replace(tmp_path, path)
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def apply_plan(name, write_fn, read_fn=None):
    global _ACTIVE_PLAN_CTX
    res = {"written": [], "skipped": [], "refused": [], "failed": [], "read_failed": []}
    safe_key = re.sub(r"[^A-Za-z0-9._-]+", "_", str(name or "").strip()).strip("._") or "state"
    path = os.path.join(_PLAN_WORK_DIR, safe_key + ".json")
    try:
        with open(path, encoding="utf-8") as f:
            plan = json.load(f)
    except FileNotFoundError:
        plan = []
    wrapped = isinstance(plan, dict) and isinstance(plan.get("items"), list)
    if not wrapped and isinstance(plan, list):
        plan = {"_vnpt_plan": True, "key": safe_key, "items": plan}
        wrapped = True
    items = plan["items"] if (isinstance(plan, dict) and isinstance(plan.get("items"), list)) else plan
    if not isinstance(items, list):
        items = []
    if wrapped:
        plan.setdefault("_vnpt_plan", True)
        plan.setdefault("key", safe_key)
    total = len(items)
    for r in items:
        if not isinstance(r, dict):
            continue
        item_id = str(r.get("id", r.get("sku", r.get("code", ""))))
        prior_status = str(r.get("status") or "").lower()
        if prior_status in ("verified", "skip", "skipped"):
            if prior_status == "verified":
                res["written"].append(r.get("id"))
            elif prior_status in ("skip", "skipped"):
                res["skipped"].append(r.get("id"))
            elif prior_status == "refused":
                res["refused"].append((r.get("id"), None))
            continue
        status, readback_ok, error = "failed", None, "invalid plan item"
        failure_stage = "write"
        prior_ctx = dict(_ACTIVE_PLAN_CTX)
        _ACTIVE_PLAN_CTX.update({"plan_key": safe_key, "item_id": item_id})
        try:
            if "id" not in r:
                res["failed"].append(None)
                status, error = "failed", "plan item missing id"
            elif r.get("skip") or r.get("action") == "skip":
                res["skipped"].append(r.get("id"))
                status, error = "skipped", ""
            else:
                live = None
                if read_fn is not None:
                    failure_stage = "read"
                    try:
                        live = read_fn(r)
                    except Exception as exc:
                        raise RuntimeError(f"{type(exc).__name__}: {exc}") from exc
                    if live is None and r.get("baseline") is not None:
                        raise RuntimeError("read_fn returned None before write")
                    if live is not None and not isinstance(live, dict):
                        raise RuntimeError(f"read_fn returned {type(live).__name__}, expected dict")
                    if _match(live, r.get("target")):
                        res["skipped"].append(r.get("id"))
                        status, error = "skipped", ""
                    elif not _match(live, r.get("baseline")):
                        res["refused"].append((r.get("id"), live))
                        status, error = "failed", "baseline mismatch"
                    else:
                        failure_stage = "write"
                        write_fn(r)
                        failure_stage = "read"
                        try:
                            after = read_fn(r)
                        except Exception as exc:
                            raise RuntimeError(f"{type(exc).__name__}: {exc}") from exc
                        if after is not None and not isinstance(after, dict):
                            res["read_failed"].append((r.get("id"), f"read_fn returned {type(after).__name__}, expected dict"))
                            status, error = "failed", f"read_fn returned {type(after).__name__}, expected dict"
                        elif after is None and r.get("target") is not None:
                            res["read_failed"].append((r.get("id"), "read_fn returned None after write"))
                            status, error = "failed", "read_fn returned None after write"
                        else:
                            readback_ok = _match(after, r.get("target"))
                        if readback_ok is None:
                            pass
                        elif readback_ok:
                            res["written"].append(r.get("id"))
                            status, error = "verified", ""
                        else:
                            res["failed"].append(r.get("id"))
                            status, error = "readback_mismatch", "readback did not match target"
                else:
                    write_fn(r)
                    res["written"].append(r.get("id"))
                    status, error = "written_unverified", ""
        except Exception as exc:
            if failure_stage == "read":
                res["read_failed"].append((r.get("id"), str(exc)))
            else:
                res["failed"].append(r.get("id"))
            error = str(exc)[:160]
        finally:
            _ACTIVE_PLAN_CTX.update(prior_ctx)
            r.update({"status": status, "readback_ok": readback_ok, "error": error})
            if wrapped:
                _plan_progress_save(path, plan)
    if res["refused"] or res["failed"] or res["read_failed"]:
        print("[vnpt_kit WARN] apply_plan refused/failed/read_failed:", res["refused"][:5], res["failed"][:5], res["read_failed"][:5], file=sys.stderr)
    counts = {"verified": 0, "unverified": 0, "pending": 0, "skipped": 0, "failed": 0}
    for item in items:
        if isinstance(item, dict):
            st = item.get("status", "pending")
            if st == "verified": counts["verified"] += 1
            elif st in ("written_unverified", "done"): counts["unverified"] += 1
            elif st == "pending": counts["pending"] += 1
            elif st in ("skip", "skipped"): counts["skipped"] += 1
            elif st in ("failed", "readback_mismatch", "error"): counts["failed"] += 1
    print(f"[PLAN_PROGRESS key={safe_key} total={total} verified={counts['verified']} unverified={counts['unverified']} pending={counts['pending']} skipped={counts['skipped']} failed={counts['failed']}]")
    return res


def plan_summary(work_dir: str = "/tmp/work") -> list[dict]:
    summaries = []
    for filename in glob.glob(os.path.join(work_dir, "*.json")):
        if os.path.basename(filename) in ("pager_seen.json", "index.json", "answer.json"):
            continue
        try:
            with open(filename, encoding="utf-8") as f:
                plan = json.load(f)
        except (OSError, ValueError):
            continue
        if not isinstance(plan, dict) or not isinstance(plan.get("items"), list):
            continue
        if plan.get("_vnpt_plan") is not True:
            continue
        summary = {"key": plan.get("key", os.path.splitext(os.path.basename(filename))[0]), "total": len(plan["items"]), "actionable": 0, "done_verified": 0, "written_unverified": 0, "pending": 0, "skipped": 0, "failed": 0, "pending_ids": []}
        for idx, item in enumerate(plan["items"], 1):
            if not isinstance(item, dict):
                continue
            st = item.get("status")
            explicit_skip = bool(item.get("skip")) or item.get("action") == "skip"
            skip = explicit_skip or st in ("skip", "skipped")
            if not skip: summary["actionable"] += 1
            if explicit_skip: summary["skipped"] += 1
            elif st == "verified": summary["done_verified"] += 1
            elif st in ("written_unverified", "done"): summary["written_unverified"] += 1
            elif st in (None, "pending") and not skip: summary["pending"] += 1
            elif st in ("skip", "skipped"): summary["skipped"] += 1
            elif st in ("failed", "readback_mismatch", "error"): summary["failed"] += 1
            if not skip and st in (None, "pending", "failed", "readback_mismatch", "error"):
                ident = next((item[k] for k in ("id", "sku", "code", "ma", "key", "name") if item.get(k) not in (None, "")), f"#{idx}")
                summary["pending_ids"].append(str(ident)[:80])
                summary["pending_ids"] = summary["pending_ids"][:10]
        summaries.append(summary)
    return summaries


read_csv = read_table
'''


def _load_vn_encoding_src() -> str:
    """Append pure-stdlib vn_encoding.py directly into /tmp/vnpt_kit.py (single source of truth)."""
    src = Path(__file__).with_name("vn_encoding.py").read_text(encoding="utf-8")
    kept = [
        ln for ln in src.splitlines()
        if ln.strip() not in (
            "from __future__ import annotations",
            "import re",
            "import unicodedata",
            "from typing import Any",
        )
    ]
    return "\n\n# --- vn_encoding (auto-embedded from helper/vn_encoding.py) ---\n" + "\n".join(kept) + "\n"


VNPT_KIT_PY = VNPT_KIT_PY + _load_vn_encoding_src()
