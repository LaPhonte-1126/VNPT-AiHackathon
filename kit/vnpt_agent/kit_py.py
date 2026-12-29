VNPT_KIT_PY = r'''"""Compact helpers uploaded into VNPT task containers."""
from __future__ import annotations

import csv
import hashlib
import html
import io
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime
from pathlib import Path
from typing import Any
from xml.etree import ElementTree as ET

import chardet
import openpyxl
from bs4 import BeautifulSoup

LAST_RECALC_ERRORS: list[str] = []
_WRITE_LOG = "/tmp/work/writes.jsonl"
_BIN_SIGS = (b"%PDF", b"PK\x03\x04", b"\x89PNG", b"\xff\xd8\xff")


def _origin(url: str) -> tuple[str, str, int | None]:
    p = urllib.parse.urlsplit(url)
    return p.scheme.lower(), (p.hostname or "").lower(), p.port


def _as_bytes(body: Any, content_type: str | None) -> bytes | None:
    if body is None:
        return None
    if isinstance(body, bytes):
        return body
    if isinstance(body, str):
        return body.encode("utf-8")
    if "json" in (content_type or "").lower():
        return json.dumps(body, ensure_ascii=False).encode("utf-8")
    if isinstance(body, dict):
        return urllib.parse.urlencode(body, doseq=True).encode()
    return str(body).encode("utf-8")


def _snippet(raw: bytes, limit: int = 500) -> str:
    return raw[:limit].decode("utf-8", "replace")


def _prior_write(method: str, url: str, digest: str) -> bool:
    try:
        with open(_WRITE_LOG, "r", encoding="utf-8") as f:
            for line in f:
                row = json.loads(line)
                if (row.get("method") == method and row.get("url") == url
                        and row.get("sha256") == digest
                        and row.get("ok") is not False
                        and 200 <= int(row.get("status", 0)) < 300):
                    return True
    except (OSError, ValueError):
        return False
    return False


def _log_write(method: str, url: str, status: int, digest: str, raw: bytes, confirmed: bool = True) -> None:
    is_login = method == "POST" and status == 200 and _login_form(raw)
    row = {"method": method, "url": url, "status": status,
           "ok": (200 <= status < 300) and confirmed and not is_login,
           "sha256": digest, "resp_snip": _snippet(raw), "ts": time.time()}
    try:
        os.makedirs(os.path.dirname(_WRITE_LOG), exist_ok=True)
        with open(_WRITE_LOG, "a", encoding="utf-8") as f:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
    except OSError as exc:
        print(f"[vnpt] write log unavailable: {exc}", file=sys.stderr)


class _SafeRedirect(urllib.request.HTTPRedirectHandler):
    def __init__(self, initial: str, cookie: str | None):
        self.initial = _origin(initial)
        self.cookie = cookie

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        redirected = super().redirect_request(req, fp, code, msg, headers, newurl)
        if redirected is not None and _origin(newurl) != self.initial:
            redirected.remove_header("Cookie")
            redirected.remove_header("cookie")
        return redirected


class HttpSession:
    def __init__(self, cookie: str = "", base_url: str = ""):
        self.cookie = cookie.strip()
        self.base_url = base_url.rstrip("/")
        self._confirm_warned: set = set()
        self._endpoint_writes: dict[tuple[str, str], int] = {}

    @classmethod
    def from_session_file(cls, path: str = "/app/.session", base_url: str = ""):
        return cls(load_session(path), base_url)

    def _url(self, url: str, params: dict | None = None) -> str:
        target = urllib.parse.urljoin(self.base_url + "/", url) if self.base_url and not urllib.parse.urlsplit(url).scheme else url
        if params:
            p = urllib.parse.urlsplit(target)
            q = urllib.parse.parse_qsl(p.query, keep_blank_values=True) + list(params.items())
            target = urllib.parse.urlunsplit((p.scheme, p.netloc, p.path, urllib.parse.urlencode(q, doseq=True), p.fragment))
        if any(ord(c) > 127 for c in target):
            p = urllib.parse.urlsplit(target)
            q_path = urllib.parse.quote(p.path, safe="/:@!$&'()*+,;=-._~%")
            target = urllib.parse.urlunsplit((p.scheme, p.netloc, q_path, p.query, p.fragment))
        if not self.base_url:
            p = urllib.parse.urlsplit(target)
            if p.scheme and p.netloc:
                self.base_url = f"{p.scheme}://{p.netloc}"
        return target

    def _send(self, method, url, *, body=None, content_type=None, params=None, headers=None,
              referer=None, cookie=None, timeout=20, parse_json=False, allow_duplicate=False):
        method = method.upper()
        if isinstance(body, dict) and not content_type:
            content_type = "application/x-www-form-urlencoded"
        target = self._url(url, params)
        payload = _as_bytes(body, content_type)
        digest = hashlib.sha256(payload or b"").hexdigest()
        mutating = method in {"POST", "PUT", "PATCH", "DELETE"}
        if mutating and not allow_duplicate and _prior_write(method, target, digest):
            print(f"[vnpt] SKIPPED identical {method} {target} (HTTP 2xx already recorded for this exact payload). "
                  f"Verify DB/UI state first; pass allow_duplicate=True ONLY if state has NOT changed.",
                  file=sys.stderr)
            return 0, {"idempotent_skip": True, "http_sent": False, "note": "NOT sent — identical 2xx write already logged. Read DB/UI state; pass allow_duplicate=True ONLY if state did not change."}
        request_headers = dict(headers or {})
        request_headers.setdefault("User-Agent", "VNPT-Agent/1.0")
        if content_type:
            request_headers.setdefault("Content-Type", content_type)
        if referer:
            request_headers["Referer"] = referer
        use_cookie = self.cookie if cookie is None else cookie
        if use_cookie:
            request_headers["Cookie"] = use_cookie
        req = urllib.request.Request(target, data=payload, headers=request_headers, method=method)
        opener = urllib.request.build_opener(_SafeRedirect(target, use_cookie))
        try:
            with opener.open(req, timeout=timeout) as response:
                status, raw = response.status, response.read()
                response_type = response.headers.get("Content-Type", "")
        except urllib.error.HTTPError as exc:
            status, raw = exc.code, exc.read()
            response_type = exc.headers.get("Content-Type", "") if exc.headers else ""
        except urllib.error.URLError as exc:
            status, raw, response_type = 0, str(exc).encode(), ""
        if mutating:
            is_login = method == "POST" and status == 200 and _login_form(raw)
            confirm = _confirm_form(raw, target) if (method == "POST" and status == 200 and not is_login) else None
            confirmed_write = True
            if confirm:
                sent_keys = set()
                if isinstance(body, dict):
                    sent_keys = {str(k) for k in body.keys()}
                elif payload:
                    try:
                        parsed_json = json.loads(payload.decode("utf-8"))
                        if isinstance(parsed_json, dict):
                            sent_keys = {str(k) for k in parsed_json.keys()}
                    except (UnicodeDecodeError, ValueError):
                        try:
                            sent_keys = set(urllib.parse.parse_qs(payload.decode("utf-8"), keep_blank_values=True).keys())
                        except (UnicodeDecodeError, ValueError):
                            pass
                new_hidden = [f for f in confirm.get("fields", []) if f.get("type") == "hidden" and f.get("name") and str(f["name"]) not in sent_keys]
                if new_hidden:
                    confirmed_write = False
                    nh_info = ", ".join(f"{f['name']}={f['value']!r}" for f in new_hidden)
                    print(f"[vnpt] POST returned HTTP 200 HTML 2-step confirmation form (action={confirm.get('action')}, new_hidden_fields=[{nh_info}]) "
                          f"— chưa ghi DB ở bước 1; hãy gửi lại tới action trên kèm đầy đủ các hidden fields này rồi đọc lại DB/danh sách.",
                          file=sys.stderr)
                else:
                    dedup_key = (confirm.get("action"), tuple(f.get("name") for f in confirm.get("fields", [])))
                    if dedup_key not in self._confirm_warned:
                        self._confirm_warned.add(dedup_key)
                        finfo = ", ".join(f"{f['name']}={f['value']!r}" if f.get("type") == "hidden" else str(f["name"])
                                          for f in confirm.get("fields", []))
                        print(f"[vnpt] POST returned HTTP 200 with HTML form (action={confirm.get('action')}, fields=[{finfo}]) "
                              f"— đọc nội dung phản hồi và kiểm tra lại danh sách/DB TRƯỚC khi gửi lại; có thể server đã lưu rồi render lại form, hoặc đang chờ bước xác nhận 2 bước.",
                              file=sys.stderr)
            _log_write(method, target, status, digest, raw, confirmed=confirmed_write)
            target_path = urllib.parse.urlsplit(target).path
            if confirmed_write and 200 <= status < 300 and not is_login:
                _ek = (method, target_path)
                _cnt = self._endpoint_writes.get(_ek, 0) + 1
                self._endpoint_writes[_ek] = _cnt
                if _cnt in (6, 10, 15, 20):
                    print(f"[vnpt] LƯU Ý: {method} {target_path} đã ghi 2xx {_cnt} lần trong phiên — kiểm tra DB tránh ghi trùng lặp.", file=sys.stderr)
            sent_json = "json" in (content_type or "").lower()
            if sent_json:
                path_in_forms = False
                if status in (400, 415, 422):
                    try:
                        with open("/tmp/work/forms.jsonl", "r", encoding="utf-8") as _ff:
                            for _fl in _ff:
                                if not _fl.strip(): continue
                                _fr = json.loads(_fl)
                                _fa = urllib.parse.urlsplit(str(_fr.get("action", ""))).path
                                if _fa and _fa == target_path:
                                    path_in_forms = True
                                    break
                    except (OSError, ValueError):
                        pass
                if "text/html" in response_type.lower() or confirm is not None or path_in_forms:
                    print(f"[vnpt] CẢNH BÁO: đã gửi application/json (post_json) tới endpoint HTML form (status={status}, path={target_path}) — đổi sang s.post_form(url, data).", file=sys.stderr)
        if method == "GET" and raw.startswith(_BIN_SIGS):
            print(f"[vnpt] GET returned binary data ({response_type or 'unknown content type'}): {target}", file=sys.stderr)
        if method == "POST" and status == 200 and _login_form(raw):
            print(f"[vnpt] POST returned a login form: {target}", file=sys.stderr)
        if parse_json:
            try:
                return status, json.loads(raw.decode("utf-8-sig"))
            except (UnicodeDecodeError, ValueError):
                return status, None
        return status, raw

    def get(self, url, **kwargs): return self._send("GET", url, **kwargs)
    def head(self, url, **kwargs): return self._send("HEAD", url, **kwargs)
    def get_json(self, url, **kwargs): return self._send("GET", url, parse_json=True, **kwargs)
    def get_bytes(self, url, **kwargs): return self._send("GET", url, **kwargs)
    def post(self, url, body=None, **kwargs): return self._send("POST", url, body=body, **kwargs)
    def post_form(self, url, data=None, **kwargs): return self._send("POST", url, body=data or {}, content_type="application/x-www-form-urlencoded", **kwargs)
    def post_json(self, url, data=None, **kwargs): return self._send("POST", url, body=data, content_type="application/json", **kwargs)
    def put(self, url, body=None, **kwargs): return self._send("PUT", url, body=body, **kwargs)
    def put_json(self, url, data=None, **kwargs): return self._send("PUT", url, body=data, content_type="application/json", **kwargs)
    def patch(self, url, body=None, **kwargs): return self._send("PATCH", url, body=body, **kwargs)
    def patch_json(self, url, data=None, **kwargs): return self._send("PATCH", url, body=data, content_type="application/json", **kwargs)
    def delete(self, url, **kwargs): return self._send("DELETE", url, **kwargs)
    def delete_json(self, url, **kwargs): return self._send("DELETE", url, parse_json=True, **kwargs)

    def download(self, url, dest, **kwargs):
        dest = os.fspath(dest)
        real = os.path.realpath(dest)
        for p in ("/app/files", "/app/du_lieu_cu", "/app/backup"):
            root = os.path.realpath(p)
            if real == root or real.startswith(root + os.sep):
                raise PermissionError(f"refused write to protected path: {dest}")
        status, raw = self.get_bytes(url, **kwargs)
        if not 200 <= status < 300:
            raise OSError(f"download failed with HTTP {status}")
        os.makedirs(os.path.dirname(os.path.abspath(dest)), exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=os.path.dirname(os.path.abspath(dest)))
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(raw)
            os.replace(tmp, dest)
        finally:
            if os.path.exists(tmp): os.unlink(tmp)
        return dest

    def get_many(self, urls, max_workers=6, timeout=15, headers=None):
        def one(url): return self.get(url, timeout=timeout, headers=headers)
        with ThreadPoolExecutor(max_workers=max_workers) as pool: return list(pool.map(one, urls))

    def post_many(self, specs, max_workers=4, timeout=20, headers=None, allow_duplicate=False):
        def one(spec):
            method = spec.get("method", "POST")
            return self._send(method, spec["url"], body=spec.get("body"), content_type=spec.get("content_type"),
                              timeout=timeout, headers=headers, allow_duplicate=allow_duplicate)
        with ThreadPoolExecutor(max_workers=max_workers) as pool: results = list(pool.map(one, specs))
        if any(code in (405, 415, 501) for code, _ in results):
            raise RuntimeError("server rejected a write method or content type")
        return results

    def get_all_pages(self, url, *, params=None, page_param="page", max_pages=50):
        base = dict(params or {})
        out, seen = [], set()
        for page in range(1, max_pages + 1):
            query = dict(base, **{page_param: page})
            status, data = self.get_json(url, params=query)
            if status < 200 or status >= 300 or not data: return out
            key = json.dumps(data, sort_keys=True, ensure_ascii=False, default=str)
            if key in seen: return out
            seen.add(key)
            if isinstance(data, list): out.extend(data)
            elif isinstance(data, dict):
                rows = next((v for v in data.values() if isinstance(v, list)), None)
                if rows is None: out.append(data)
                else: out.extend(rows)
            else: out.append(data)
        print(f"[vnpt] pagination stopped at max_pages={max_pages}: {url}", file=sys.stderr)
        return out

    http_forms = staticmethod(lambda raw: http_forms(raw))
    discover_write_endpoints = staticmethod(lambda raw: discover_write_endpoints(raw))
    extract_tables = staticmethod(lambda raw: extract_tables(raw))


def load_session(path="/app/.session") -> str:
    try:
        with open(path, encoding="utf-8-sig") as f: return f.readline().strip()
    except OSError:
        return ""


def _soup(raw): return BeautifulSoup(raw or "", "html.parser")


def http_forms(html_text) -> list[dict]:
    forms = []
    for form in _soup(html_text).find_all("form"):
        fields = []
        for node in form.find_all(["input", "textarea", "select", "button"]):
            name = node.get("name")
            if not name: continue
            value = node.get("value", "")
            if node.name == "textarea": value = node.get_text()
            elif node.name == "select":
                selected = node.find("option", selected=True) or node.find("option")
                value = selected.get("value", selected.get_text()) if selected else ""
            fields.append({"name": name, "value": value, "type": node.get("type", node.name)})
        action = form.get("action", "")
        method = form.get("method", "GET").upper()
        field_names = [f["name"] for f in fields]
        if method == "POST" and action:
            entry = {"method": method, "action": action, "fields": field_names}
            key = (method, action, tuple(field_names))
            try:
                entries = []
                seen = set()
                try:
                    with open('/tmp/work/forms.jsonl', 'r', encoding='utf-8') as f:
                        for line in f:
                            if not line.strip(): continue
                            row = json.loads(line)
                            k = (str(row.get("method", "")), str(row.get("action", "")),
                                 tuple(str(x) for x in (row.get("fields") or [])))
                            if k in seen: continue
                            seen.add(k); entries.append(row)
                except (OSError, ValueError, json.JSONDecodeError):
                    entries = []
                if key not in seen:
                    entries.append(entry)
                entries = entries[-24:]
                os.makedirs('/tmp/work', exist_ok=True)
                with open('/tmp/work/forms.jsonl', 'w', encoding='utf-8') as f:
                    for row in entries:
                        f.write(json.dumps(row, ensure_ascii=False) + "\n")
            except OSError:
                pass
        forms.append({"action": action, "method": method,
                      "enctype": form.get("enctype", "application/x-www-form-urlencoded"), "fields": fields})
    return forms


def _login_form(raw):
    soup = _soup(raw.decode("utf-8", "replace") if isinstance(raw, bytes) else raw)
    return bool(soup.find("input", attrs={"type": re.compile("^password$", re.I)}))


def _confirm_form(raw: bytes, target: str) -> dict | None:
    """Detect a 2-step HTML confirmation form returned with HTTP 200 on a mutating POST."""
    text = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else str(raw)
    if "<form" not in text.lower() or _login_form(raw):
        return None
    target_path = urllib.parse.urlsplit(target).path
    for form in http_forms(text):
        if form.get("method") != "POST":
            continue
        fields = form.get("fields", [])
        if (not form.get("action") or form.get("action") == target_path
                or any(f.get("type") == "hidden" for f in fields)):
            return form
    return None


def extract_tables(html_text) -> list[list[dict[str, str]]]:
    result = []
    for table in _soup(html_text).find_all("table"):
        rows = []
        for tr in table.find_all("tr"):
            cells = [c.get_text(" ", strip=True) for c in tr.find_all(["th", "td"], recursive=False)]
            if cells: rows.append(cells)
        if not rows: continue
        headers = rows[0] if table.find("th") else [f"column_{i + 1}" for i in range(max(map(len, rows)))]
        body = rows[1:] if table.find("th") else rows
        result.append([{headers[i] if i < len(headers) else f"column_{i + 1}": v for i, v in enumerate(row)} for row in body])
    return result


def discover_write_endpoints(text) -> list[dict[str, str]]:
    found: list[tuple[str, str]] = []
    t = text or ""
    # fetch(url, {method: ...}) — read method from the options dict, default POST
    for m in re.finditer(r"fetch\s*\(\s*['\"]([^'\"]+)['\"]\s*(?:,\s*\{([^}]*)\})?", t, re.I | re.S):
        method_match = re.search(r"method\s*:\s*['\"](post|put|patch|delete)", m.group(2) or "", re.I)
        method = method_match.group(1).upper() if method_match else "POST"
        found.append((method, m.group(1)))
    specs = [
        (r"axios\.(post|put|patch|delete)\s*\(\s*['\"]([^'\"]+)['\"]", 0, 1),
        (r"<form\b[^>]*action=['\"]([^'\"]+)['\"][^>]*method=['\"](post|put|patch|delete)['\"]", 1, 0),
        (r'hx-(post|put|patch|delete)\s*=\s*["\']([^"\']+)["\']', 0, 1),
        (r'\.open\s*\(\s*["\'](post|put|patch|delete)["\']\s*,\s*["\']([^"\']+)["\']', 0, 1),
        (r'\$\.(?:post|ajax)\s*\(\s*["\']([^"\']+)["\']', None, 0),
    ]
    for pattern, method_idx, url_idx in specs:
        for m in re.finditer(pattern, t, re.I | re.S):
            groups = m.groups()
            method = "POST" if method_idx is None else groups[method_idx].upper()
            found.append((method, groups[url_idx]))
    return [{"method": m, "url": u} for m, u in dict.fromkeys(found)]


def pager_info(html_text) -> dict | None:
    soup = _soup(html_text)
    links = [(a.get_text(" ", strip=True), a.get("href", "")) for a in soup.find_all("a", href=True)]
    nums = [int(t) for t, _ in links if t.isdigit()]
    next_link = next((a.get("href", "") for a in soup.find_all("a", href=True)
                      if a.get("rel") and "next" in a.get("rel")), None)
    if not next_link:
        next_link = next((href for text, href in links if text.lower() in {"next", "sau", ">", "›", "→"}), None)
    if not nums and not next_link: return None
    return {"current": max(nums) if nums else None, "pages": max(nums) if nums else None, "next": next_link}


def read_json(path):
    with open(path, encoding="utf-8-sig") as f: return json.load(f)


def write_json(path, data, indent=2) -> str:
    path = os.fspath(path)
    if data in ([], {}, None) and os.path.isfile(path) and os.path.getsize(path):
        os.makedirs("/tmp/work/cache", exist_ok=True)
        shutil.copy2(path, os.path.join("/tmp/work/cache", "prev_" + os.path.basename(path) + ".bak"))
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f: json.dump(data, f, ensure_ascii=False, indent=indent)
    return path


def write_csv(path, rows, fieldnames=None, delimiter=",") -> str:
    rows = list(rows)
    if fieldnames is None:
        fieldnames = list(rows[0]) if rows and isinstance(rows[0], dict) else []
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames, delimiter=delimiter, extrasaction="ignore")
        if fieldnames: writer.writeheader()
        for row in rows:
            writer.writerow(row if isinstance(row, dict) else dict(zip(fieldnames, row)))
    return os.fspath(path)


def decode_vn_bytes(raw: bytes) -> tuple[str, str]:
    for enc in ("utf-8-sig", "utf-8"):
        try: return raw.decode(enc), enc
        except UnicodeDecodeError: pass
    guess = chardet.detect(raw).get("encoding")
    for enc in (guess, "cp1258", "cp1252"):
        if enc:
            try: return raw.decode(enc), enc
            except (UnicodeDecodeError, LookupError): pass
    decoded = raw.decode("cp1252", "replace")
    n = decoded.count("\ufffd")
    if n:
        print(f'[vnpt] decode_vn_bytes: fallback cp1252 ({n} replacement chars)', file=sys.stderr)
    return decoded, "cp1252"


def _read_csv(path):
    raw = Path(path).read_bytes()
    text, _ = decode_vn_bytes(raw)
    sample = text[:8192]
    try: dialect = csv.Sniffer().sniff(sample, delimiters=",;\t|")
    except csv.Error: dialect = csv.excel
    rows = list(csv.reader(io.StringIO(text), dialect))
    if not rows: return []
    headers = _headers(rows[0])
    return [dict(zip(headers, row)) for row in rows[1:] if any(str(v).strip() for v in row)]


def _headers(values):
    out, counts = [], {}
    for i, value in enumerate(values):
        name = str(value).strip() or f"column_{i + 1}"
        counts[name] = counts.get(name, 0) + 1
        out.append(name if counts[name] == 1 else f"{name}_{counts[name]}")
    return out


def read_table(path, sheet=None) -> list[dict]:
    ext = Path(path).suffix.lower()
    if ext == ".json":
        data = read_json(path)
        if isinstance(data, list): return [dict(x) if isinstance(x, dict) else {"value": x} for x in data]
        return [data] if isinstance(data, dict) else []
    if ext in (".csv", ".tsv", ".txt"): return _read_csv(path)
    if ext in (".xlsx", ".xlsm", ".xltx", ".xltm"):
        try:
            use_merged = os.path.getsize(path) <= 2_000_000
        except OSError:
            use_merged = False
        wb = openpyxl.load_workbook(path, read_only=not use_merged, data_only=True)
        try:
            ws = wb[sheet] if sheet else wb.active
            merged_map = {}
            if use_merged and getattr(ws, "merged_cells", None) and ws.merged_cells.ranges:
                for rng in ws.merged_cells.ranges:
                    top_val = ws.cell(rng.min_row, rng.min_col).value
                    for mr in range(rng.min_row, rng.max_row + 1):
                        for mc in range(rng.min_col, rng.max_col + 1):
                            merged_map[(mr, mc)] = top_val
            if merged_map:
                rows = []
                for r_idx, row in enumerate(ws.iter_rows(values_only=True), 1):
                    rows.append(tuple(merged_map.get((r_idx, c_idx), val) for c_idx, val in enumerate(row, 1)))
            else:
                rows = list(ws.iter_rows(values_only=True))
            first = next((i for i, row in enumerate(rows) if any(v is not None and str(v).strip() for v in row)), None)
            if first is None: return []
            headers = _headers(rows[first])
            return [dict(zip(headers, row)) for row in rows[first + 1:] if any(v is not None for v in row)]
        finally:
            wb.close()
    if ext == ".xls":
        converted, outdir = _convert_xls(path)
        try: return read_table(converted, sheet)
        finally: shutil.rmtree(outdir, ignore_errors=True)
    raise ValueError(f"unsupported table format: {ext}")


def _convert_xls(path, timeout=25):
    if not shutil.which("libreoffice"): raise OSError("LibreOffice is required to read .xls")
    outdir = tempfile.mkdtemp(prefix="vnpt-xls-")
    result = subprocess.run(["libreoffice", "--headless", "-env:UserInstallation=file://" + tempfile.mkdtemp(),
                             "--convert-to", "xlsx", "--outdir", outdir, os.path.abspath(path)],
                            capture_output=True, timeout=timeout)
    target = os.path.join(outdir, Path(path).stem + ".xlsx")
    if result.returncode or not os.path.exists(target): raise OSError(result.stderr.decode("utf-8", "replace"))
    return target, outdir


def read_xlsx_sheets(path) -> dict[str, dict]:
    values = openpyxl.load_workbook(path, data_only=True, read_only=False)
    formulas = openpyxl.load_workbook(path, data_only=False, read_only=False)
    output = {}
    for wsv in values.worksheets:
        wsf = formulas[wsv.title]
        cells, formula_map = {}, {}
        for row in wsv.iter_rows():
            for cell in row:
                if cell.value is not None: cells[cell.coordinate] = cell.value
                value = wsf[cell.coordinate].value
                if isinstance(value, str) and value.startswith("=") and value != "=": formula_map[cell.coordinate] = value
        output[wsv.title] = {"max_row": wsv.max_row, "max_col": wsv.max_column, "cells": cells,
                             "formulas": formula_map, "merged_cells": [str(r) for r in wsv.merged_cells.ranges]}
    values.close(); formulas.close()
    return output


def _set_full_calc(wb):
    wb.calculation.fullCalcOnLoad = True
    wb.calculation.forceFullCalc = True
    wb.calculation.calcMode = "auto"


def update_xlsx_cells(path, sheet, updates, out_path=None) -> str:
    wb = openpyxl.load_workbook(path)
    ws = wb[sheet] if sheet else wb.active
    for ref, value in updates.items(): ws[ref] = value
    _set_full_calc(wb)
    target = os.fspath(out_path or path)
    os.makedirs(os.path.dirname(os.path.abspath(target)), exist_ok=True)
    wb.save(target); wb.close()
    return target


def _scan_xlsx_formula_errors(path):
    wb = openpyxl.load_workbook(path, data_only=True, read_only=True)
    errors, needles = [], {"#REF!", "#DIV/0!", "#VALUE!", "#NAME?", "#N/A", "#NUM!"}
    for ws in wb.worksheets:
        for row in ws.iter_rows():
            for cell in row:
                if isinstance(cell.value, str) and cell.value in needles: errors.append(f"{ws.title}!{cell.coordinate}: {cell.value}")
    wb.close()
    return errors


def recalc_xlsx(path, timeout=30) -> list[str]:
    global LAST_RECALC_ERRORS
    LAST_RECALC_ERRORS = []
    if not shutil.which("libreoffice"): LAST_RECALC_ERRORS = ["LibreOffice unavailable"]; return LAST_RECALC_ERRORS
    src = os.path.abspath(path)
    with tempfile.TemporaryDirectory(prefix="vnpt-lo-") as tmp:
        profile = os.path.join(tmp, "profile")
        try:
            subprocess.run(["libreoffice", "--headless", f"-env:UserInstallation=file://{profile}",
                            "--convert-to", "xlsx", "--outdir", tmp, src], check=True,
                           capture_output=True, timeout=timeout)
            candidate = os.path.join(tmp, os.path.basename(src))
            if os.path.exists(candidate): shutil.copy2(candidate, src)
            LAST_RECALC_ERRORS = _scan_xlsx_formula_errors(src)
        except (OSError, subprocess.SubprocessError, zipfile.BadZipFile) as exc:
            LAST_RECALC_ERRORS = [str(exc)]
    return LAST_RECALC_ERRORS


def write_xlsx(path, sheets, recalc=False) -> str:
    global LAST_RECALC_ERRORS
    if not recalc: LAST_RECALC_ERRORS = []
    wb = openpyxl.Workbook()
    wb.remove(wb.active)
    names, used = [], set()
    for original, rows in sheets.items():
        name = re.sub(r"[\\/*?:\[\]]", "_", str(original))[:31] or "Sheet"
        base, n = name, 1
        while name in used:
            suffix = f"_{n}"; name = base[:31-len(suffix)] + suffix; n += 1
        used.add(name); names.append(name)
        ws = wb.create_sheet(name)
        for row in rows:
            if isinstance(row, dict):
                if ws.max_row == 1 and ws.max_column == 1 and ws["A1"].value is None: ws.append(list(row))
                ws.append(list(row.values()))
            else: ws.append(list(row) if isinstance(row, (list, tuple)) else [row])
    if not names: wb.create_sheet("Sheet1")
    _set_full_calc(wb)
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    wb.save(path); wb.close()
    if recalc: recalc_xlsx(path)
    return os.fspath(path)


def read_pdf(path, page_start=1, page_end=None, timeout=20) -> str:
    pdf_err = ""
    text = ""
    if shutil.which("pdftotext"):
        args = ["pdftotext", "-f", str(max(1, page_start))]
        if page_end is not None: args += ["-l", str(page_end)]
        args += ["-layout", path, "-"]
        try:
            proc = subprocess.run(args, capture_output=True, timeout=timeout)
            if proc.returncode == 0:
                out = proc.stdout.decode("utf-8", "replace")
                if out.strip():
                    return out
                text = out
            else:
                pdf_err = f"pdftotext rc={proc.returncode}: {proc.stderr.decode('utf-8', 'replace').strip()[:200]}"
        except (OSError, subprocess.SubprocessError) as exc:
            pdf_err = f"pdftotext error: {exc}"
    try:
        from pypdf import PdfReader
        reader = PdfReader(path)
        pages = reader.pages[max(page_start - 1, 0):page_end]
        pypdf_text = "\n".join(page.extract_text() or "" for page in pages)
        if pypdf_text.strip():
            return pypdf_text
    except (OSError, ValueError, zipfile.BadZipFile, ImportError):
        pass
    try:
        by_src = ocr_index().get("by_source") or {}
        norm_p = os.path.abspath(os.fspath(path))
        matched_recs = by_src.get(os.fspath(path)) or by_src.get(norm_p)
        if not matched_recs:
            for k, recs in by_src.items():
                if os.path.abspath(str(k)) == norm_p:
                    matched_recs = recs
                    break
        if matched_recs:
            ocr_parts = []
            for rec in sorted(matched_recs, key=lambda r: int(r.get("page", 1))):
                pg = int(rec.get("page", 1))
                if pg < max(1, page_start):
                    continue
                if page_end is not None and pg > page_end:
                    continue
                op = rec.get("ocr_path", "")
                if op and os.path.isfile(op):
                    ocr_parts.append(Path(op).read_text(encoding="utf-8", errors="replace"))
            if any(p.strip() for p in ocr_parts):
                return "\n".join(ocr_parts)
    except (OSError, ValueError, TypeError):
        pass
    if not text.strip():
        if pdf_err:
            print(f"[vnpt] read_pdf: failed for {path} ({pdf_err})", file=sys.stderr)
        else:
            print(f"[vnpt] read_pdf: empty text for {path} (may be scanned PDF — use OCR/view_image)", file=sys.stderr)
    return text


def read_docx(path) -> list[str]:
    from docx import Document
    doc = Document(path)
    result = []
    seen_hf = set()

    def _collect_part(part):
        for p in part.paragraphs:
            t = p.text.strip()
            if t and t not in seen_hf:
                seen_hf.add(t)
                result.append(t)
        for table in part.tables:
            for row in table.rows:
                line = " | ".join(cell.text.strip() for cell in row.cells)
                if line.strip(" |") and line not in seen_hf:
                    seen_hf.add(line)
                    result.append(line)

    for sec in doc.sections:
        _collect_part(sec.header)
    for p in doc.paragraphs:
        if p.text.strip():
            result.append(p.text)
    for table in doc.tables:
        for row in table.rows:
            result.append(" | ".join(cell.text.strip() for cell in row.cells))
    for sec in doc.sections:
        _collect_part(sec.footer)
    return result


_XML_SKIP_TAGS = {"Signature", "DSig", "X509Certificate", "X509Data", "SignedInfo", "SignatureValue"}


def read_xml(path, max_items=400) -> list[dict]:
    root = ET.parse(path).getroot()
    result = []
    total = 0

    def _walk(node):
        nonlocal total
        for child in node:
            tag = child.tag.rsplit("}", 1)[-1]
            if tag in _XML_SKIP_TAGS:
                continue
            total += 1
            if len(result) < max_items:
                result.append({"tag": tag, "text": (child.text or "").strip(),
                               "attrs": dict(child.attrib)})
            _walk(child)

    _walk(root)
    if total > max_items:
        print(f"[vnpt] read_xml: truncated at max_items={max_items}", file=sys.stderr)
    return result


def search_files(root="/app", contains=None, exts=None, max_hits=40) -> list[dict]:
    wanted = {x.lower() if x.startswith(".") else "." + x.lower() for x in exts} if exts else None
    hits = []
    for base, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if not d.startswith(".")]
        for name in files:
            path = os.path.join(base, name)
            if wanted and Path(name).suffix.lower() not in wanted: continue
            if contains:
                try: text = Path(path).read_text(encoding="utf-8", errors="ignore")
                except OSError: continue
                if contains.lower() not in text.lower(): continue
            hits.append({"path": path, "name": name, "size": os.path.getsize(path)})
            if len(hits) >= max_hits:
                print(f"[vnpt] search_files: truncated at max_hits={max_hits}", file=sys.stderr)
                return hits
    return hits


def normalize_nfc(s): return unicodedata.normalize("NFC", str(s))


def strip_vn_accents(s):
    s = normalize_nfc(s).replace("đ", "d").replace("Đ", "D")
    return "".join(c for c in unicodedata.normalize("NFD", s) if unicodedata.category(c) != "Mn")


def match_vn_entity(text, candidates):
    key = strip_vn_accents(text).casefold().strip()
    return next((candidate for candidate in candidates if strip_vn_accents(candidate).casefold().strip() == key), None)


def parse_vn_number(val) -> float | None:
    if val is None or isinstance(val, bool): return None
    if isinstance(val, (int, float)):
        return float(val) if math.isfinite(float(val)) else None
    s = str(val).strip().lower().replace("đ", "").replace("vnđ", "").replace("vnd", "").replace("₫", "")
    s = re.sub(r"\s", "", s)
    s = re.sub(r"[^0-9,().-]", "", s)
    negative = s.startswith("(") and s.endswith(")")
    s = s.strip("()")
    s = re.sub(r"[^0-9,.-]", "", s)
    if not s or s in {"-", ".", ","}: return None
    if "," in s and "." in s:
        if s.rfind(",") > s.rfind("."): s = s.replace(".", "").replace(",", ".")
        else: s = s.replace(",", "")
    elif "," in s:
        chunks = s.split(",")
        s = "".join(chunks) if all(len(x) == 3 for x in chunks[1:]) else s.replace(",", ".")
    elif s.count(".") > 1:
        chunks = s.split("."); s = "".join(chunks) if all(len(x) == 3 for x in chunks[1:]) else s
    elif "." in s and len(s.rsplit(".", 1)[1]) == 3:
        s = s.replace(".", "")
    try:
        result = float(s)
        if negative: result = -abs(result)
        return result if math.isfinite(result) else None
    except ValueError: return None


def parse_vn_date(val) -> str | None:
    if val is None: return None
    if isinstance(val, datetime): return val.date().isoformat()
    if isinstance(val, date): return val.isoformat()
    s = str(val).strip()
    if not s: return None
    s = re.sub(r"[T ]\d{1,2}:.*$", "", s)
    for fmt in ("%d/%m/%Y", "%d-%m-%Y", "%Y-%m-%d", "%Y/%m/%d", "%d.%m.%Y", "%d/%m/%y"):
        try: return datetime.strptime(s, fmt).date().isoformat()
        except ValueError: pass
    return None


def save_plan(key, items):
    path = os.path.join("/tmp/work", f"{key}.json")
    payload = {"_vnpt_plan": True, "items": [{**(x if isinstance(x, dict) else {"value": x}), "status": "pending"} for x in items]}
    return write_json(path, payload)


def plan_summary() -> list[dict]:
    root = "/tmp/work"
    result = []
    try: paths = list(Path(root).glob("*.json"))
    except OSError: return result
    for path in paths:
        try: data = read_json(path)
        except (OSError, ValueError): continue
        if data.get("_vnpt_plan"):
            items = data.get("items", [])
            result.append({"path": str(path), "total": len(items),
                           "done": sum(i.get("status") == "done" for i in items),
                           "failed": sum(i.get("status") == "failed" for i in items)})
    return result


def apply_plan(plan_path, apply_fn):
    plan = read_json(plan_path)
    for item in plan.get("items", []):
        if item.get("status") == "done": continue
        try:
            result = apply_fn(item)
            item["status"] = "done"
            item["result"] = result
            item.pop("error", None)
        except (OSError, ValueError, urllib.error.URLError) as exc:
            item["status"] = "failed"
            item["error"] = str(exc)
        fd, temp = tempfile.mkstemp(dir=os.path.dirname(os.path.abspath(plan_path)))
        with os.fdopen(fd, "w", encoding="utf-8") as f: json.dump(plan, f, ensure_ascii=False, indent=2)
        os.replace(temp, plan_path)
    return plan


def ocr_index() -> dict:
    try:
        data = read_json("/tmp/work/ocr/index.json")
        if isinstance(data, dict):
            return {"by_source": data.get("by_source", {}), "by_ocr_path": data.get("by_ocr_path", {})}
    except (OSError, ValueError, json.JSONDecodeError):
        pass
    return {"by_source": {}, "by_ocr_path": {}}


def enum_of(items, field) -> list[str]:
    return sorted({str(item[field]) for item in items if isinstance(item, dict) and item.get(field) is not None})


def assert_enum(val, allowed, label=""):
    if val not in allowed: raise ValueError(f"{label or 'value'} must be one of: {', '.join(map(str, allowed))}")
    return val


__all__ = [
    "HttpSession", "load_session", "http_forms",
    "extract_tables", "discover_write_endpoints", "pager_info",
    "read_json", "write_json", "write_csv", "read_table",
    "read_xlsx_sheets", "update_xlsx_cells", "LAST_RECALC_ERRORS",
    "recalc_xlsx", "write_xlsx", "read_pdf", "read_docx", "read_xml",
    "search_files", "decode_vn_bytes", "normalize_nfc", "strip_vn_accents",
    "match_vn_entity", "parse_vn_number", "parse_vn_date", "save_plan",
    "plan_summary", "apply_plan", "ocr_index", "enum_of", "assert_enum",
]
'''
