"""Reusable in-container toolkit and resource-aware helpers for VNPT harness v4."""
from __future__ import annotations

import json
import re
from typing import Any

# Uploaded once per container to /tmp/vnpt_kit.py (0 LLM tokens).
# Pure Python stdlib (openpyxl optional) so it runs in every d1..d6 container.
VNPT_KIT_PY = r'''"""Lightweight helper toolkit for VNPT Track 2 tasks (auto-installed at /tmp/vnpt_kit.py)."""
from __future__ import annotations

import csv
import datetime as _dt
import html as _html
import http.cookiejar
import json
import os
import re
import shutil
import subprocess
import tempfile
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
import zipfile
from html.parser import HTMLParser
from typing import Any


def read_pdf(path: str, page_start: int | None = None, page_end: int | None = None, timeout: int = 20) -> str:
    """Extract layout-preserving text from a PDF via pdftotext (no pypdf/fitz needed)."""
    cmd = ["pdftotext", "-layout"]
    if page_start is not None:
        cmd += ["-f", str(int(page_start))]
    if page_end is not None:
        cmd += ["-l", str(int(page_end))]
    cmd += [path, "-"]
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=False)
    if res.returncode != 0:
        raise RuntimeError(f"pdftotext rc={res.returncode}: {(res.stderr or res.stdout)[:400]}")
    return res.stdout


def read_docx(path: str) -> list[str]:
    """Read paragraphs and tables from a .docx file using Python stdlib only."""
    lines: list[str] = []
    ns = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
    with zipfile.ZipFile(path, "r") as zf:
        raw = zf.read("word/document.xml")
    root = ET.fromstring(raw)
    body = root.find(f"{ns}body")
    if body is None:
        return lines
    for child in body:
        tag = child.tag
        if tag == f"{ns}p":
            txt = "".join(t.text or "" for t in child.iter(f"{ns}t")).strip()
            if txt:
                lines.append(txt)
        elif tag == f"{ns}tbl":
            for tr in child.findall(f"{ns}tr"):
                cells = []
                for tc in tr.findall(f"{ns}tc"):
                    ctxt = " ".join(
                        "".join(t.text or "" for t in p.iter(f"{ns}t")).strip()
                        for p in tc.findall(f"{ns}p")
                    ).strip()
                    cells.append(ctxt)
                if any(cells):
                    lines.append(" | ".join(cells))
    return lines


def _convert_xls_to_xlsx(path: str, timeout: int = 25) -> tuple[str, str]:
    """Convert legacy .xls to a temporary .xlsx via LibreOffice. Returns (xlsx_path, tmp_dir)."""
    tmp_dir = tempfile.mkdtemp(prefix="lo_xls_")
    try:
        subprocess.run(
            ["libreoffice", "--headless", "--convert-to", "xlsx", "--outdir", tmp_dir, path],
            check=False,
            timeout=timeout,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except (subprocess.TimeoutExpired, FileNotFoundError) as e:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        raise RuntimeError(f"Cannot convert .xls via LibreOffice: {e}") from e
    base = os.path.splitext(os.path.basename(path))[0] + ".xlsx"
    out_p = os.path.join(tmp_dir, base)
    if not os.path.isfile(out_p) or os.path.getsize(out_p) == 0:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        raise RuntimeError(f"LibreOffice did not produce converted .xlsx for {path}")
    return out_p, tmp_dir


def read_xml(path: str, max_items: int = 200) -> list[dict[str, Any]]:
    """Parse XML into flat list of dicts (leaf tag -> text) for quick inspection/export."""
    import xml.etree.ElementTree as _ET
    root = _ET.parse(path).getroot()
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
        for ch in children:
            key = _strip_ns(ch.tag)
            sub_children = list(ch)
            val: Any = _flatten(ch) if sub_children else (ch.text or "").strip()
            if key in row:
                if not isinstance(row[key], list):
                    row[key] = [row[key]]
                row[key].append(val)
            else:
                row[key] = val
        return row
    items = [_flatten(ch) for ch in list(root)[:max_items]]
    return items if items else [_flatten(root)]


def read_json(path: str) -> Any:
    """Read UTF-8/UTF-8-SIG JSON file cleanly."""
    with open(path, "r", encoding="utf-8-sig", errors="replace") as f:
        return json.load(f)


def write_json(path: str, data: Any, indent: int = 2) -> str:
    """Write UTF-8 JSON (ensure_ascii=False, creates parent dirs)."""
    os.makedirs(os.path.dirname(os.path.abspath(path)) or ".", exist_ok=True)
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
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="") as f:
        if rows and isinstance(rows[0], dict):
            cols = fieldnames or list(rows[0].keys())
            w = csv.DictWriter(f, fieldnames=cols, delimiter=delimiter, extrasaction="ignore")
            w.writeheader()
            for r in rows:
                if any(v is not None and str(v).strip() != "" for v in r.values()):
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
        rels_map: dict[str, str] = {}
        if "xl/_rels/workbook.xml.rels" in names:
            rr = ET.fromstring(zf.read("xl/_rels/workbook.xml.rels"))
            for rel in rr:
                rid = rel.attrib.get("Id", "")
                tgt = rel.attrib.get("Target", "").lstrip("/")
                if not tgt.startswith("xl/"):
                    tgt = "xl/" + tgt
                rels_map[rid] = tgt
        wb_root = ET.fromstring(zf.read("xl/workbook.xml"))
        sheet_items: list[tuple[str, str]] = []
        for idx, sh in enumerate(wb_root.iter(f"{ns_m}sheet"), 1):
            sname = sh.attrib.get("name", f"Sheet{idx}")
            rid = sh.attrib.get(f"{ns_r}id", "")
            target = rels_map.get(rid, f"xl/worksheets/sheet{idx}.xml")
            sheet_items.append((sname, target))
        if sheet:
            sheet_items = [it for it in sheet_items if it[0] == sheet] or sheet_items[:1]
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
        rels_map: dict[str, str] = {}
        if "xl/_rels/workbook.xml.rels" in names:
            rr = ET.fromstring(zf.read("xl/_rels/workbook.xml.rels"))
            for rel in rr:
                rid = rel.attrib.get("Id", "")
                tgt = rel.attrib.get("Target", "").lstrip("/")
                if not tgt.startswith("xl/"):
                    tgt = "xl/" + tgt
                rels_map[rid] = tgt
        wb_root = ET.fromstring(zf.read("xl/workbook.xml"))
        sheet_items: list[tuple[str, str]] = []
        for idx, sh in enumerate(wb_root.iter(f"{ns_m}sheet"), 1):
            sname = sh.attrib.get("name", f"Sheet{idx}")
            rid = sh.attrib.get(f"{ns_r}id", "")
            target = rels_map.get(rid, f"xl/worksheets/sheet{idx}.xml")
            sheet_items.append((sname, target))
        if sheet:
            sheet_items = [it for it in sheet_items if it[0] == sheet] or sheet_items[:1]
        for sname, target in sheet_items:
            if target not in names:
                continue
            ws_root = ET.fromstring(zf.read(target))
            cells: dict[str, Any] = {}
            formulas: dict[str, str] = {}
            max_row = 0
            max_col = 0
            for row_el in ws_root.iter(f"{ns_m}row"):
                rnum = int(row_el.attrib.get("r", 0) or 0)
                if rnum > max_row:
                    max_row = rnum
                for c_el in row_el.findall(f"{ns_m}c"):
                    ref = c_el.attrib.get("r", "")
                    ci = _col_idx(ref) + 1
                    if ci > max_col:
                        max_col = ci
                    f_el = c_el.find(f"{ns_m}f")
                    if f_el is not None and f_el.text:
                        formulas[ref] = "=" + f_el.text.lstrip("=")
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
            out[sname] = {"max_row": max_row, "max_col": max_col, "cells": cells, "formulas": formulas}
    return out


def update_xlsx_cells(path: str, sheet: str | None, updates: dict[str, Any], out_path: str | None = None) -> str:
    """Update specific cell refs (e.g. {'C2': 150000, 'D2': 'Đạt'}) in an existing XLSX without openpyxl.

    Preserves all other sheets, styles, and formatting. Values starting with '=' are written as formulas.
    """
    ns_m_uri = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
    ns_m = "{" + ns_m_uri + "}"
    ns_r = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
    ET.register_namespace("", ns_m_uri)
    ET.register_namespace("r", "http://schemas.openxmlformats.org/officeDocument/2006/relationships")
    dest = out_path or path
    with zipfile.ZipFile(path, "r") as zin:
        names = zin.namelist()
        rels_map: dict[str, str] = {}
        if "xl/_rels/workbook.xml.rels" in names:
            rr = ET.fromstring(zin.read("xl/_rels/workbook.xml.rels"))
            for rel in rr:
                rid = rel.attrib.get("Id", "")
                tgt = rel.attrib.get("Target", "").lstrip("/")
                if not tgt.startswith("xl/"):
                    tgt = "xl/" + tgt
                rels_map[rid] = tgt
        wb_root = ET.fromstring(zin.read("xl/workbook.xml"))
        target_xml = None
        for idx, sh in enumerate(wb_root.iter(f"{ns_m}sheet"), 1):
            sname = sh.attrib.get("name", f"Sheet{idx}")
            rid = sh.attrib.get(f"{ns_r}id", "")
            tgt = rels_map.get(rid, f"xl/worksheets/sheet{idx}.xml")
            if target_xml is None and (sheet is None or sname == sheet):
                target_xml = tgt
        if not target_xml or target_xml not in names:
            raise ValueError(f"Sheet not found: {sheet}")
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
            digits = "".join(ch for ch in ref if ch.isdigit())
            if not digits:
                continue
            rnum = int(digits)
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
                v_el = ET.SubElement(c_el, f"{ns_m}v")
                v_el.text = str(val)
            elif isinstance(val, str) and val.startswith("="):
                f_el = ET.SubElement(c_el, f"{ns_m}f")
                f_el.text = val[1:]
            else:
                c_el.attrib["t"] = "inlineStr"
                is_el = ET.SubElement(c_el, f"{ns_m}is")
                t_el = ET.SubElement(is_el, f"{ns_m}t")
                t_el.text = str(val)
        new_xml = ET.tostring(ws_root, encoding="utf-8", xml_declaration=True)
        tmp_dest = dest + ".tmp"
        with zipfile.ZipFile(tmp_dest, "w", zipfile.ZIP_DEFLATED) as zout:
            for item in zin.infolist():
                data = new_xml if item.filename == target_xml else zin.read(item.filename)
                zout.writestr(item, data)
    os.replace(tmp_dest, dest)
    return dest


def read_table(path: str, sheet: str | None = None) -> list[dict[str, Any]]:
    """Read CSV, JSON, or XLSX into a list of dicts with automatic encoding/delimiter detection."""
    low = path.lower()
    if low.endswith(".json"):
        with open(path, "r", encoding="utf-8-sig") as f:
            data = json.load(f)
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
                ws = wb[sheet] if sheet else wb[wb.sheetnames[0]]
                rows = list(ws.iter_rows(values_only=True))
                wb.close()
        finally:
            if tmp_dir:
                shutil.rmtree(tmp_dir, ignore_errors=True)
        if not rows:
            return []
        headers = [str(c).strip() if c is not None else f"col_{i}" for i, c in enumerate(rows[0])]
        return [
            {headers[i]: (r[i] if i < len(r) else None) for i in range(len(headers))}
            for r in rows[1:]
            if any(v is not None and str(v).strip() != "" for v in r)
        ]
    for enc in ("utf-8-sig", "utf-8", "cp1258", "cp1252"):
        try:
            with open(path, "r", encoding=enc, errors="strict", newline="") as f:
                raw_all = f.read()
            sample = raw_all[:4096]
            delim = "\t" if sample.count("\t") > sample.count(",") else (";" if sample.count(";") > sample.count(",") else ",")
            reader = csv.DictReader(raw_all.splitlines(), delimiter=delim)
            return [dict(r) for r in reader]
        except UnicodeDecodeError:
            continue
    raise ValueError(f"Cannot decode table file: {path}")


def recalc_xlsx(path: str, timeout: int = 30) -> list[str]:
    """Recalculate XLSX formulas via LibreOffice in an isolated temp dir; replace atomically."""
    prof_dir = tempfile.mkdtemp(prefix="lo_prof_")
    out_tmp = tempfile.mkdtemp(prefix="lo_out_")
    try:
        subprocess.run(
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
            stderr=subprocess.DEVNULL,
        )
        converted = os.path.join(out_tmp, os.path.splitext(os.path.basename(path))[0] + ".xlsx")
        if os.path.isfile(converted) and os.path.getsize(converted) > 0:
            stage = path + ".recalc.tmp"
            shutil.copy2(converted, stage)
            os.replace(stage, path)
        else:
            return [f"recalc_xlsx: LibreOffice did not output recalculated file for {path}"]
    except (subprocess.TimeoutExpired, FileNotFoundError) as e:
        return [f"recalc_xlsx: {e}"]
    finally:
        shutil.rmtree(prof_dir, ignore_errors=True)
        shutil.rmtree(out_tmp, ignore_errors=True)
    errs: list[str] = []
    err_tokens = ("#REF!", "#DIV/0!", "#VALUE!", "#NAME?", "#N/A", "#NUM!")
    try:
        import openpyxl
    except ModuleNotFoundError:
        for sname, rows in list(_read_xlsx_stdlib(path).items())[:8]:
            for ridx, row in enumerate(rows[:1000], 1):
                for cidx, cv in enumerate(row, 1):
                    if isinstance(cv, str) and any(t in cv for t in err_tokens):
                        errs.append(f"{sname}!R{ridx}C{cidx}: {cv}")
        return errs[:20]
    wb_f = openpyxl.load_workbook(path, read_only=True, data_only=False)
    wb_v = openpyxl.load_workbook(path, read_only=True, data_only=True)
    for name in wb_f.sheetnames[:8]:
        for ridx, (rf, rv) in enumerate(zip(wb_f[name].iter_rows(max_row=1000, values_only=True), wb_v[name].iter_rows(max_row=1000, values_only=True)), 1):
            for cidx, (cf, cv) in enumerate(zip(rf, rv), 1):
                if isinstance(cf, str) and cf.startswith("=") and cv is None:
                    errs.append(f"{name}!R{ridx}C{cidx}: uncached formula {cf[:40]}")
                elif isinstance(cv, str) and any(t in cv for t in err_tokens):
                    errs.append(f"{name}!R{ridx}C{cidx}: {cv}")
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


def _write_xlsx_stdlib(path: str, sheets: dict[str, list[list[Any]]]) -> None:
    """Minimal pure-stdlib XLSX writer used when openpyxl is not installed."""
    import zipfile as _zf
    from xml.sax.saxutils import escape as _esc

    items = list(sheets.items()) or [("Sheet1", [])]
    sheet_names = [str(k)[:31] or f"Sheet{i}" for i, (k, _) in enumerate(items, 1)]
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
    wb_sheets = "".join(
        f'<sheet name="{_esc(name, {'"': "&quot;"})}" sheetId="{i}" r:id="rId{i}"/>'
        for i, name in enumerate(sheet_names, 1)
    )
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
    with _zf.ZipFile(path, "w", _zf.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", content_types)
        zf.writestr("_rels/.rels", rels)
        zf.writestr("xl/workbook.xml", workbook)
        zf.writestr("xl/_rels/workbook.xml.rels", wb_rels)
        for i, (_, rows) in enumerate(items, 1):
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


def write_xlsx(path: str, sheets: dict[str, list[list[Any]]], recalc: bool = False) -> str:
    """Write dict of {sheet_name: rows} to XLSX; falls back to stdlib if openpyxl is missing."""
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    try:
        import openpyxl
    except ModuleNotFoundError:
        _write_xlsx_stdlib(path, sheets)
    else:
        wb = openpyxl.Workbook()
        first = True
        for name, rows in sheets.items():
            ws = wb.active if first else wb.create_sheet(title=name[:31])
            ws.title = name[:31]
            first = False
            for row in rows:
                ws.append(list(row))
        wb.save(path)
    if recalc:
        recalc_xlsx(path)
    return path


def parse_vn_date(val: Any) -> _dt.date | None:
    """Parse common Vietnamese/ISO dates or Excel serial numbers."""
    if val is None:
        return None
    if isinstance(val, _dt.datetime):
        return val.date()
    if isinstance(val, _dt.date):
        return val
    if isinstance(val, (int, float)) and 20000 < val < 80000:
        return (_dt.datetime(1899, 12, 30) + _dt.timedelta(days=int(val))).date()
    s = str(val).strip()
    for pat, order in (
        (r"^(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})", ("y", "m", "d")),
        (r"^(\d{1,2})[-/.](\d{1,2})[-/.](\d{4})", ("d", "m", "y")),
        (r"^(\d{1,2})[-/.](\d{1,2})[-/.](\d{2})$", ("d", "m", "y2")),
    ):
        m = re.match(pat, s)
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
    """Parse Vietnamese formatted numbers (e.g. '1.234.567,5', '500k', '1,2tr')."""
    if val is None:
        return None
    if isinstance(val, (int, float)):
        return float(val)
    s = str(val).strip().lower().replace("vnd", "").replace("đ", "").replace(" ", "")
    if not s:
        return None
    mult = 1.0
    if s.endswith("tr"):
        mult, s = 1_000_000.0, s[:-2]
    elif s.endswith("k"):
        mult, s = 1_000.0, s[:-1]
    if "," in s and "." in s:
        if s.rfind(",") > s.rfind("."):
            s = s.replace(".", "").replace(",", ".")
        else:
            s = s.replace(",", "")
    elif s.count(".") >= 2 or (s.count(".") == 1 and len(s.split(".")[1]) == 3):
        s = s.replace(".", "")
    elif s.count(",") >= 2 or (s.count(",") == 1 and len(s.split(",")[1]) == 3):
        s = s.replace(",", "")
    elif "," in s:
        s = s.replace(",", ".")
    try:
        return float(s) * mult
    except ValueError:
        return None


def normalize_nfc(text: str) -> str:
    """Normalize Vietnamese Unicode to NFC and collapse redundant spaces."""
    return re.sub(r"[ \t]+", " ", unicodedata.normalize("NFC", text or "")).strip()


class _FormExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.forms: list[dict[str, Any]] = []
        self._cur: dict[str, Any] | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        ad = {k.lower(): (v or "") for k, v in attrs}
        if tag == "form":
            self._cur = {"action": ad.get("action", ""), "method": ad.get("method", "GET").upper(), "fields": []}
        elif self._cur is not None and tag in ("input", "select", "textarea"):
            self._cur["fields"].append({
                "tag": tag,
                "name": ad.get("name", ""),
                "type": ad.get("type", ""),
                "value": ad.get("value", ""),
            })

    def handle_endtag(self, tag: str) -> None:
        if tag == "form" and self._cur is not None:
            self.forms.append(self._cur)
            self._cur = None


def http_forms(html_text: str) -> list[dict[str, Any]]:
    """Extract all HTML forms (action, method, fields including hidden CSRF tokens)."""
    p = _FormExtractor()
    p.feed(_html.unescape(html_text or ""))
    return p.forms


class _TableExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.tables: list[list[list[str]]] = []
        self._cur_table: list[list[str]] | None = None
        self._cur_row: list[str] | None = None
        self._cur_cell: list[str] | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "table":
            self._cur_table = []
        elif tag == "tr" and self._cur_table is not None:
            self._cur_row = []
        elif tag in ("td", "th") and self._cur_row is not None:
            self._cur_cell = []

    def handle_data(self, data: str) -> None:
        if self._cur_cell is not None:
            self._cur_cell.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag in ("td", "th") and self._cur_cell is not None and self._cur_row is not None:
            self._cur_row.append(re.sub(r"\s+", " ", "".join(self._cur_cell)).strip())
            self._cur_cell = None
        elif tag == "tr" and self._cur_row is not None and self._cur_table is not None:
            if any(self._cur_row):
                self._cur_table.append(self._cur_row)
            self._cur_row = None
        elif tag == "table" and self._cur_table is not None:
            if self._cur_table:
                self.tables.append(self._cur_table)
            self._cur_table = None


def extract_tables(html_text: str) -> list[list[dict[str, str]]]:
    """Extract HTML tables as lists of dicts (first row as header)."""
    p = _TableExtractor()
    p.feed(_html.unescape(html_text or ""))
    out: list[list[dict[str, str]]] = []
    for tbl in p.tables:
        if len(tbl) < 2:
            continue
        hdr = [h or f"col_{i}" for i, h in enumerate(tbl[0])]
        out.append([{hdr[i]: (r[i] if i < len(r) else "") for i in range(len(hdr))} for r in tbl[1:]])
    return out


class HttpSession:
    """Stateful HTTP client keeping CookieJar across login/CSRF/POST steps."""

    def __init__(self, cookie: str | None = None) -> None:
        self.cj = http.cookiejar.CookieJar()
        self.default_cookie = cookie
        self.opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(self.cj))

    @classmethod
    def from_session_file(cls, path: str = "/app/.session") -> "HttpSession":
        """Create a session pre-loaded with the cookie string from `/app/.session`."""
        ck = ""
        if os.path.isfile(path):
            with open(path, "r", encoding="utf-8", errors="replace") as f:
                ck = f.read().strip()
        return cls(cookie=ck or None)

    def _base_headers(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        hdr: dict[str, str] = {}
        if self.default_cookie:
            hdr["Cookie"] = self.default_cookie
        if extra:
            hdr.update(extra)
        return hdr

    def get(self, url: str, timeout: int = 20) -> tuple[int, str]:
        req = urllib.request.Request(url, headers=self._base_headers(), method="GET")
        try:
            with self.opener.open(req, timeout=timeout) as resp:
                return resp.status, resp.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode("utf-8", "replace")

    def post_form(
        self,
        url: str,
        data: dict[str, Any],
        referer: str | None = None,
        timeout: int = 20,
        cookie: str | None = None,
    ) -> tuple[int, str]:
        body = urllib.parse.urlencode(data).encode("utf-8")
        extra = {"Content-Type": "application/x-www-form-urlencoded"}
        if referer:
            extra["Referer"] = referer
        if cookie:
            extra["Cookie"] = cookie
        req = urllib.request.Request(url, data=body, headers=self._base_headers(extra), method="POST")
        try:
            with self.opener.open(req, timeout=timeout) as resp:
                return resp.status, resp.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode("utf-8", "replace")

    def post(
        self,
        url: str,
        data: dict[str, Any] | None = None,
        json: Any = None,
        headers: dict[str, str] | None = None,
        referer: str | None = None,
        timeout: int = 20,
    ) -> tuple[int, Any]:
        """Dispatch POST like requests.Session.post (json -> post_json, data -> post_form)."""
        if json is not None:
            return self.post_json(url, json, headers=headers, timeout=timeout)
        return self.post_form(url, data or {}, referer=referer, timeout=timeout)

    def get_json(self, url: str, timeout: int = 20) -> tuple[int, Any]:
        status, body = self.get(url, timeout=timeout)
        try:
            return status, json.loads(body)
        except ValueError:
            return status, body

    def post_json(self, url: str, payload: Any, headers: dict[str, str] | None = None, timeout: int = 20) -> tuple[int, Any]:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        extra = {"Content-Type": "application/json"}
        if headers:
            extra.update(headers)
        req = urllib.request.Request(url, data=body, headers=self._base_headers(extra), method="POST")
        try:
            with self.opener.open(req, timeout=timeout) as resp:
                txt = resp.read().decode("utf-8", "replace")
                try:
                    return resp.status, json.loads(txt)
                except ValueError:
                    return resp.status, txt
        except urllib.error.HTTPError as e:
            txt = e.read().decode("utf-8", "replace")
            try:
                return e.code, json.loads(txt)
            except ValueError:
                return e.code, txt

    def get_all_pages(
        self,
        url: str,
        items_key: str = "items",
        limit: int = 100,
        max_pages: int = 100,
        timeout: int = 20,
    ) -> tuple[int, list[Any]]:
        """Auto-fetch all pages (supports nextOffset, offset/total, page/total, next)."""
        def _with_params(base: str, updates: dict[str, Any]) -> str:
            parsed = urllib.parse.urlsplit(base)
            qs = dict(urllib.parse.parse_qsl(parsed.query, keep_blank_values=True))
            for k, v in updates.items():
                qs[str(k)] = str(v)
            return urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, parsed.path, urllib.parse.urlencode(qs), parsed.fragment))

        all_items: list[Any] = []
        offset = 0
        page = 1
        next_url: str | None = _with_params(url, {"limit": limit, "offset": 0})
        last_status = 0
        for _ in range(max_pages):
            if not next_url:
                break
            st, data = self.get_json(next_url, timeout=timeout)
            last_status = st
            if st >= 400 or isinstance(data, str):
                return st, all_items
            if isinstance(data, list):
                all_items.extend(data)
                break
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
            if data.get("nextOffset") is not None:
                no = int(data["nextOffset"])
                if no <= offset:
                    break
                offset = no
                next_url = _with_params(url, {"limit": limit, "offset": offset})
            elif isinstance(data.get("next"), str) and data["next"].strip():
                next_url = urllib.parse.urljoin(next_url, data["next"].strip())
            elif total is not None and len(all_items) < int(total):
                if "page" in data:
                    page += 1
                    next_url = _with_params(url, {"limit": limit, "page": page})
                else:
                    offset += len(batch)
                    next_url = _with_params(url, {"limit": limit, "offset": offset})
            else:
                break
            if total is not None and len(all_items) >= int(total):
                break
        return last_status, all_items


def http_get(url: str, cookie: str | None = None, timeout: int = 20) -> tuple[int, str]:
    """Perform a simple HTTP GET returning (status_code, body_text)."""
    hdr = {"Cookie": cookie} if cookie else {}
    req = urllib.request.Request(url, headers=hdr, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "replace")


def get_json(url: str, timeout: int = 20) -> tuple[int, Any]:
    """Shortcut using /app/.session cookie file to GET JSON."""
    return HttpSession.from_session_file("/app/.session").get_json(url, timeout=timeout)


def post_json(url: str, payload: Any, headers: dict[str, str] | None = None, timeout: int = 20) -> tuple[int, Any]:
    """Shortcut using /app/.session cookie file to POST JSON."""
    return HttpSession.from_session_file("/app/.session").post_json(url, payload, headers=headers, timeout=timeout)


def post_form(url: str, data: dict[str, Any], referer: str | None = None, timeout: int = 20) -> tuple[int, str]:
    """Shortcut using /app/.session cookie file to POST form data."""
    return HttpSession.from_session_file("/app/.session").post_form(url, data, referer=referer, timeout=timeout)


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
    with open(path, "r", encoding="utf-8", errors="replace") as f:
        return f.read()
'''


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
