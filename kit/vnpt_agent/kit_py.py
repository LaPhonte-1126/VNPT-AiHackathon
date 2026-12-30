VNPT_KIT_PY = r'''"""Compact helpers uploaded into VNPT task containers."""
from __future__ import annotations

import ast
import csv
import fnmatch
import hashlib
import html
import io
import json
import math
import os
import posixpath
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
from html.parser import HTMLParser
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


def _body_preview(body: Any, content_type: str | None, limit: int = 280) -> str:
    if not body:
        return ""
    sensitive = {
        "password", "passwd", "secret", "token", "api_key", "apikey",
        "csrf", "_csrf", "csrf_token", "csrfmiddlewaretoken", "_token",
        "authenticity_token", "__requestverificationtoken", "requestverificationtoken", "session_nonce",
    }
    try:
        raw = body.decode("utf-8", "replace") if isinstance(body, (bytes, bytearray)) else str(body)
        if "json" in (content_type or "").lower():
            obj = json.loads(raw)
            if isinstance(obj, dict):
                clean = {k: v for k, v in obj.items() if str(k).lower() not in sensitive}
                return re.sub(r"\s+", " ", json.dumps(clean, ensure_ascii=False)).strip()[:limit]
            return re.sub(r"\s+", " ", raw).strip()[:limit]
        items = urllib.parse.parse_qsl(raw, keep_blank_values=True)
        if items:
            parts = [f"{k}={re.sub(r'\s+', ' ', v).strip()}" for k, v in items if str(k).lower() not in sensitive]
            return "; ".join(parts)[:limit]
        return re.sub(r"\s+", " ", raw).strip()[:limit]
    except (UnicodeDecodeError, ValueError, TypeError):
        return ""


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


def _prior_write_url_count(method: str, url: str) -> int:
    count = 0
    try:
        with open(_WRITE_LOG, "r", encoding="utf-8") as f:
            for line in f:
                row = json.loads(line)
                if (row.get("method") == method and row.get("url") == url
                        and row.get("ok") is not False
                        and 200 <= int(row.get("status", 0)) < 300):
                    count += 1
    except (OSError, ValueError):
        return 0
    return count


def _log_write(method: str, url: str, status: int, digest: str, raw: bytes, confirmed: bool = True,
               payload: bytes | None = None, content_type: str | None = None, reason: str = "") -> None:
    is_login = method == "POST" and status == 200 and _login_form(raw)
    row = {"method": method, "url": url, "status": status,
           "ok": (200 <= status < 300) and confirmed and not is_login,
           "sha256": digest, "resp_snip": _snippet(raw), "ts": time.time()}
    if reason:
        row["reason"] = reason
    preview = _body_preview(payload, content_type) if payload else ""
    if preview:
        row["payload_preview"] = preview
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

    @classmethod
    def from_session_file(cls, path: str = "/app/.session", base_url: str = ""):
        return cls(load_session(path), base_url)

    def _url(self, url: str, params: dict | None = None) -> str:
        target = urllib.parse.urljoin(self.base_url + "/", url) if self.base_url and not urllib.parse.urlsplit(url).scheme else url
        if params:
            p = urllib.parse.urlsplit(target)
            q = urllib.parse.parse_qsl(p.query, keep_blank_values=True) + list(params.items())
            target = urllib.parse.urlunsplit((p.scheme, p.netloc, p.path, urllib.parse.urlencode(q, doseq=True), p.fragment))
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
        if method in {"POST", "PUT", "PATCH"}:
            prior_hits = _prior_write_url_count(method, target)
            if prior_hits >= 1:
                print(f"[WARNING] REPEAT_WRITE_URL: {target} đã có {prior_hits} lần {method} 2xx trước đó trong phiên này "
                      f"— form HTML reset về trống KHÔNG có nghĩa lần trước thất bại; đọc lại danh sách/DB thật trước khi gửi tiếp.",
                      file=sys.stderr)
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
            is_json_req = "json" in (content_type or "").lower()
            is_html_resp = ("html" in (response_type or "").lower()) or (b"<form" in raw[:8192].lower())
            ct_mismatch_form = None
            if method == "POST" and status == 200 and not is_login and is_json_req:
                if confirm and "json" not in (confirm.get("enctype") or "application/x-www-form-urlencoded").lower():
                    ct_mismatch_form = confirm
                elif is_html_resp:
                    ct_mismatch_form = _known_urlencoded_form(target)
            confirmed_write = True
            write_reason = ""
            if ct_mismatch_form:
                confirmed_write = False
                write_reason = "json_to_html_form"
                action = ct_mismatch_form.get("action") or urllib.parse.urlsplit(target).path
                enctype = ct_mismatch_form.get("enctype") or "application/x-www-form-urlencoded"
                dedup_key = ("ct_mismatch", action)
                if dedup_key not in self._confirm_warned:
                    self._confirm_warned.add(dedup_key)
                    finfo = ", ".join(
                        f"{f['name']}={f['value']!r}" if isinstance(f, dict) and f.get("type") == "hidden"
                        else (str(f["name"]) if isinstance(f, dict) else str(f))
                        for f in ct_mismatch_form.get("fields", [])
                    )
                    print(
                        f"[vnpt] CẢNH BÁO LỆCH CONTENT-TYPE: đã gửi POST application/json (post_json) tới {target}, "
                        f"nhưng server trả HTTP 200 kèm HTML <form enctype={enctype!r} action={action!r} fields=[{finfo}]>. "
                        f"HTML form thường bỏ qua JSON body và KHÔNG lưu dữ liệu (không tính vào writes_2xx) — "
                        f"hãy kiểm tra phản hồi/DB rồi gửi lại bằng s.post_form(...)!",
                        file=sys.stderr,
                    )
            elif confirm:
                dedup_key = (confirm.get("action"), tuple(f.get("name") for f in confirm.get("fields", [])))
                if dedup_key not in self._confirm_warned:
                    self._confirm_warned.add(dedup_key)
                    finfo = ", ".join(f"{f['name']}={f['value']!r}" if f.get("type") == "hidden" else str(f["name"])
                                      for f in confirm.get("fields", []))
                    print(f"[vnpt] POST returned HTTP 200 with HTML form (action={confirm.get('action')}, fields=[{finfo}]) "
                          f"— đọc nội dung phản hồi và kiểm tra lại danh sách/DB TRƯỚC khi gửi lại; có thể server đã lưu rồi render lại form, hoặc đang chờ bước xác nhận 2 bước.",
                          file=sys.stderr)
            _log_write(method, target, status, digest, raw, confirmed=confirmed_write,
                       payload=payload, content_type=content_type, reason=write_reason)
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
    def _body_kw(self, body, kwargs):
        if body is None and "json" in kwargs:
            json_body = kwargs.pop("json")
            if json_body is not None:
                kwargs.setdefault("content_type", "application/json")
                return json_body
        if body is None and "data" in kwargs:
            data_body = kwargs.pop("data")
            if data_body is not None:
                return data_body
        return body

    def post(self, url, body=None, **kwargs): return self._send("POST", url, body=self._body_kw(body, kwargs), **kwargs)
    def post_form(self, url, data=None, **kwargs): return self._send("POST", url, body=data or {}, content_type="application/x-www-form-urlencoded", **kwargs)
    def post_json(self, url, data=None, **kwargs): return self._send("POST", url, body=data, content_type="application/json", **kwargs)
    def put(self, url, body=None, **kwargs): return self._send("PUT", url, body=self._body_kw(body, kwargs), **kwargs)
    def put_json(self, url, data=None, **kwargs): return self._send("PUT", url, body=data, content_type="application/json", **kwargs)
    def patch(self, url, body=None, **kwargs): return self._send("PATCH", url, body=self._body_kw(body, kwargs), **kwargs)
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
        enctype = form.get("enctype") or "application/x-www-form-urlencoded"
        field_names = [f["name"] for f in fields]
        if method == "POST" and action:
            entry = {"method": method, "action": action, "enctype": enctype, "fields": field_names}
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
                      "enctype": enctype, "fields": fields})
    return forms


def _known_urlencoded_form(target: str) -> dict | None:
    target_path = urllib.parse.urlsplit(target).path.rstrip("/") or "/"
    try:
        with open("/tmp/work/forms.jsonl", "r", encoding="utf-8") as f:
            for line in f:
                if not line.strip():
                    continue
                row = json.loads(line)
                if str(row.get("method", "")).upper() != "POST":
                    continue
                enctype = str(row.get("enctype") or "application/x-www-form-urlencoded")
                if "json" in enctype.lower():
                    continue
                action = str(row.get("action", ""))
                action_path = urllib.parse.urlsplit(urllib.parse.urljoin(target, action)).path.rstrip("/") or "/"
                if action_path == target_path:
                    return {"action": action, "method": "POST", "enctype": enctype, "fields": row.get("fields") or []}
    except (OSError, ValueError, json.JSONDecodeError):
        return None
    return None


def _login_form(raw):
    soup = _soup(raw.decode("utf-8", "replace") if isinstance(raw, bytes) else raw)
    return bool(soup.find("input", attrs={"type": re.compile("^password$", re.I)}))


def _confirm_form(raw: bytes, target: str) -> dict | None:
    """Detect a 2-step HTML confirmation form returned with HTTP 200 on a mutating POST."""
    text = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else str(raw)
    if "<form" not in text.lower() or _login_form(raw):
        return None
    target_path = urllib.parse.urlsplit(target).path.rstrip("/") or "/"
    for form in http_forms(text):
        if form.get("method") != "POST":
            continue
        fields = form.get("fields", [])
        action = form.get("action") or ""
        action_path = urllib.parse.urlsplit(urllib.parse.urljoin(target, action)).path.rstrip("/") or "/"
        if (not action or action_path == target_path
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
    if not nums and not next_link:
        return None

    current = None
    cur_node = soup.find(attrs={"aria-current": "page"})
    if cur_node:
        m = re.search(r"(\d+)", cur_node.get_text(" ", strip=True))
        if m:
            current = int(m.group(1))

    if current is None:
        page_text = soup.get_text(" ", strip=True)
        trang_m = re.search(r"trang\s*[:\s]*(\d+)", page_text, re.I)
        trang_num = int(trang_m.group(1)) if trang_m else None
        for tag in soup.find_all(["strong", "b", "span"]):
            txt = tag.get_text(" ", strip=True)
            if not txt.isdigit():
                continue
            n = int(txt)
            classes = " ".join(tag.get("class", [])).lower()
            is_active = any(k in classes for k in ("active", "current"))
            if is_active or (trang_num is not None and n == trang_num):
                current = n
                break

    pages = max(nums) if nums else None
    if current is not None and (pages is None or current > pages):
        pages = current
    return {"current": current, "pages": pages, "next": next_link}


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
        wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
        try:
            ws = wb[sheet] if sheet else wb.active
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
    from pypdf import PdfReader
    try:
        reader = PdfReader(path)
        pages = reader.pages[max(page_start - 1, 0):page_end]
        text = "\n".join(page.extract_text() or "" for page in pages)
    except (OSError, ValueError, zipfile.BadZipFile): text = ""
    if text.strip(): return text
    pdf_err = ""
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
    if not text.strip():
        idx = ocr_index().get("by_source", {})
        ocr_entries = None
        for cand in (path, os.path.abspath(path), os.path.realpath(path)):
            if cand in idx and isinstance(idx[cand], list) and idx[cand]:
                ocr_entries = idx[cand]
                break
        if ocr_entries:
            parts = []
            for ent in sorted(ocr_entries, key=lambda item: int(item.get("page", 0) or 0)):
                pg = int(ent.get("page", 0) or 0)
                if pg and (pg < max(1, page_start) or (page_end is not None and pg > page_end)):
                    continue
                if ent.get("tier") == "error":
                    continue
                ocr_p = ent.get("ocr_path")
                if ocr_p and os.path.isfile(ocr_p):
                    try:
                        chunk = Path(ocr_p).read_text(encoding="utf-8", errors="replace").strip()
                    except OSError:
                        chunk = ""
                    if chunk:
                        parts.append(chunk)
            if parts:
                return "\n\n".join(parts)
        if pdf_err:
            print(f"[vnpt] read_pdf: failed for {path} ({pdf_err})", file=sys.stderr)
        else:
            print(f"[vnpt] read_pdf: empty text for {path} (may be scanned PDF — use OCR/view_image)", file=sys.stderr)
    return text


def read_docx(path) -> list[str]:
    from docx import Document
    doc = Document(path)
    result = [p.text for p in doc.paragraphs if p.text.strip()]
    for table in doc.tables:
        for row in table.rows: result.append(" | ".join(cell.text.strip() for cell in row.cells))
    return result


def read_xml(path, max_items=200) -> list[dict]:
    root = ET.parse(path).getroot()
    result = []
    total = 0
    for node in root.iter():
        if node is root: continue
        total += 1
        if len(result) >= max_items: continue
        result.append({"tag": node.tag.rsplit("}", 1)[-1], "text": (node.text or "").strip(),
                       "attrs": dict(node.attrib)})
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


_FAST_SKIP_DIRS = frozenset({"node_modules", ".git", "__pycache__", ".venv", "venv", ".mypy_cache", ".pytest_cache"})
_FAST_LOCK_NAMES = frozenset({"package-lock.json", "yarn.lock", "pnpm-lock.yaml", "Cargo.lock", "poetry.lock", "uv.lock", "composer.lock"})
_FAST_BINARY_EXTS = frozenset({
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".ico", ".pdf", ".xlsx", ".xls",
    ".docx", ".doc", ".zip", ".tar", ".gz", ".bz2", ".xz", ".7z", ".so", ".dll", ".exe",
    ".pyc", ".pyo", ".sqlite", ".db", ".woff", ".woff2", ".ttf", ".otf", ".mp3", ".mp4",
})
_FAST_PROTECTED_DIRS = ("/app/files", "/app/du_lieu_cu", "/app/backup")
_FAST_OUTLINE_MAX_BYTES = 4 * 1024 * 1024


def _fast_is_protected(path: str) -> bool:
    cands = (
        posixpath.normpath(path.replace("\\", "/")),
        os.path.abspath(path),
        os.path.realpath(path),
    )
    prot_bases: list[str] = []
    for base in _FAST_PROTECTED_DIRS:
        prot_bases.append(base)
        rp = os.path.realpath(base).replace("\\", "/")
        if rp not in prot_bases:
            prot_bases.append(rp)
    for cand in cands:
        norm = cand.replace("\\", "/")
        for base in prot_bases:
            if norm == base or norm.startswith(base + "/"):
                return True
    return False


def _fast_is_binary(path: str) -> bool:
    ext = os.path.splitext(path)[1].lower()
    if ext in _FAST_BINARY_EXTS:
        return True
    try:
        with open(path, "rb") as f:
            chunk = f.read(4096)
        return b"\x00" in chunk
    except OSError:
        return True


def _fast_should_skip_file(name: str) -> bool:
    low = name.lower()
    return name in _FAST_LOCK_NAMES or low.endswith(".map") or ".min." in low


def _fast_trim_py_header(text: str) -> str:
    depth = 0
    in_str: str | None = None
    escaped = False
    idx = 0
    n = len(text)
    while idx < n:
        ch = text[idx]
        if in_str is not None:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == in_str:
                in_str = None
            idx += 1
            continue
        if ch in ("'", '"'):
            in_str = ch
        elif ch == "#":
            nl = text.find("\n", idx)
            if nl == -1:
                break
            idx = nl + 1
            continue
        elif ch in "([{":
            depth += 1
        elif ch in ")]}" and depth > 0:
            depth -= 1
        elif ch == ":" and depth == 0:
            return text[:idx + 1]
        idx += 1
    return text.rstrip()


def _fast_fmt_py_sig(node: Any, lines: list[str], *, skeleton: bool) -> str:
    start = getattr(node, "lineno", 1)
    end = getattr(node, "end_lineno", start)
    is_cls = isinstance(node, ast.ClassDef)
    is_async = isinstance(node, ast.AsyncFunctionDef)
    kind = "class" if is_cls else ("async def" if is_async else "def")
    body_start = node.body[0].lineno if getattr(node, "body", None) else start
    header_end = min(len(lines), max(start, body_start))
    raw_block = "\n".join(lines[start - 1:header_end])
    header_txt = _fast_trim_py_header(raw_block).rstrip()
    if skeleton:
        doc = ast.get_docstring(node) or ""
        first_doc = f"  # {doc.splitlines()[0][:100]}" if doc else ""
        return f"L{start}-L{end} {kind} {node.name}{first_doc}\n{header_txt}"
    compact = re.sub(r"\s+", " ", header_txt).strip()
    if len(compact) > 220:
        compact = compact[:217] + "..."
    return f"L{start}-L{end} {compact}"


def _fast_sample_type(values: list[str]) -> str:
    non_empty = [v.strip() for v in values if v is not None and str(v).strip() != ""]
    if not non_empty:
        return "empty"
    if all(v.lower() in ("true", "false") for v in non_empty):
        return "bool"
    try:
        for v in non_empty:
            int(v.replace(",", ""))
        return "int"
    except ValueError:
        pass
    try:
        for v in non_empty:
            float(v.replace(",", ""))
        return "float"
    except ValueError:
        pass
    return "str"


def _fast_json_schema(obj: Any, depth: int = 0) -> str:
    if isinstance(obj, dict):
        keys = list(obj.keys())[:40]
        parts = []
        for k in keys:
            v = obj[k]
            t = type(v).__name__
            if isinstance(v, (dict, list)):
                if isinstance(v, list):
                    extra = f"len={len(v)}"
                    if depth < 1 and v and isinstance(v[0], dict):
                        sub_k = list(v[0].keys())[:10]
                        extra += f", item_keys={sub_k}"
                    parts.append(f"{k}: list({extra})")
                else:
                    parts.append(f"{k}: dict(len={len(v)})")
            else:
                parts.append(f"{k}: {t}")
        more = f" (+{len(obj) - len(keys)} more)" if len(obj) > len(keys) else ""
        return "dict{" + ", ".join(parts) + "}" + more
    if isinstance(obj, list):
        head = f"list(len={len(obj)})"
        if obj and isinstance(obj[0], dict):
            head += " sample=" + _fast_json_schema(obj[0], depth + 1)
        elif obj:
            head += f" item_type={type(obj[0]).__name__}"
        return head
    return type(obj).__name__


class _FastHtmlOutlineParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._in_title = False
        self._heading_tag = ""
        self._heading_buf: list[str] = []
        self._in_table = False
        self._table_rows = 0
        self._table_headers: list[str] = []
        self._in_th = False
        self._th_buf: list[str] = []
        self.title: str = ""
        self.headings: list[str] = []
        self.forms: list[dict[str, Any]] = []
        self._cur_form: dict[str, Any] | None = None
        self.tables: list[dict[str, Any]] = []
        self.scripts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        a = {k.lower(): (v or "") for k, v in attrs}
        t = tag.lower()
        if t == "title":
            self._in_title = True
        elif t in ("h1", "h2", "h3", "h4"):
            self._heading_tag = t
            self._heading_buf = []
        elif t == "form":
            self._cur_form = {"action": a.get("action", ""), "method": (a.get("method") or "GET").upper(), "inputs": []}
        elif t in ("input", "select", "textarea") and self._cur_form is not None:
            name = a.get("name") or a.get("id") or ""
            itype = a.get("type") or t
            if name or itype:
                self._cur_form["inputs"].append(f"{name}:{itype}")
        elif t == "table":
            self._in_table = True
            self._table_rows = 0
            self._table_headers = []
        elif t == "tr" and self._in_table:
            self._table_rows += 1
        elif t == "th" and self._in_table:
            self._in_th = True
            self._th_buf = []
        elif t == "script" and a.get("src"):
            self.scripts.append(a["src"])

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t == "title":
            self._in_title = False
        elif t == self._heading_tag and self._heading_tag:
            txt = re.sub(r"\s+", " ", "".join(self._heading_buf)).strip()
            if txt:
                self.headings.append(f"{t}: {txt[:100]}")
            self._heading_tag = ""
        elif t == "form" and self._cur_form is not None:
            self.forms.append(self._cur_form)
            self._cur_form = None
        elif t == "th" and self._in_th:
            txt = re.sub(r"\s+", " ", "".join(self._th_buf)).strip()
            if txt and len(self._table_headers) < 12:
                self._table_headers.append(txt[:40])
            self._in_th = False
        elif t == "table" and self._in_table:
            self.tables.append({"rows": self._table_rows, "headers": self._table_headers})
            self._in_table = False

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self.title += data
        if self._heading_tag:
            self._heading_buf.append(data)
        if self._in_th:
            self._th_buf.append(data)


def quick_outline(path: str, max_items: int = 120, mode: str = "outline") -> str:
    """Return a concise structural outline/skeleton of a file using Python stdlib only."""
    abs_p = os.path.abspath(path)
    if not os.path.isfile(abs_p):
        return f"[quick_outline] Không tìm thấy tệp: {path}"
    ext = os.path.splitext(abs_p)[1].lower()
    try:
        file_size = os.path.getsize(abs_p)
    except OSError:
        file_size = 0
    if _fast_is_binary(abs_p):
        return (
            f"[quick_outline] Tệp nhị phân ({ext or 'binary'}, {file_size:,} bytes): {path} "
            "— dùng `read_file` thường (không `outline`) hoặc `extract_vision`/`openpyxl`."
        )
    cap = max(5, int(max_items))
    skeleton = (mode or "outline").strip().lower() == "skeleton"
    truncated_read = False
    try:
        with open(abs_p, "rb") as fb:
            raw_bytes = fb.read(_FAST_OUTLINE_MAX_BYTES + 1)
        if len(raw_bytes) > _FAST_OUTLINE_MAX_BYTES:
            raw_bytes = raw_bytes[:_FAST_OUTLINE_MAX_BYTES]
            truncated_read = True
        text = raw_bytes.decode("utf-8", errors="replace")
    except OSError as exc:
        return f"[quick_outline] Lỗi đọc {path}: {exc}"
    lines = text.splitlines()
    trunc_tag = ", truncated at 4MB" if truncated_read else ""
    out: list[str] = [f"# {path} ({len(lines)} lines, {file_size:,} bytes{trunc_tag})"]

    if ext == ".py":
        try:
            tree = ast.parse(text, filename=abs_p)
            imports: list[str] = []
            items: list[str] = []
            for node in tree.body:
                if isinstance(node, ast.Import):
                    imports.extend(alias.name for alias in node.names)
                elif isinstance(node, ast.ImportFrom):
                    imports.append(node.module or ".")
                elif isinstance(node, ast.ClassDef):
                    items.append(_fast_fmt_py_sig(node, lines, skeleton=skeleton))
                    for sub in node.body:
                        if isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef)):
                            sig = _fast_fmt_py_sig(sub, lines, skeleton=skeleton)
                            items.append("  " + sig.replace("\n", "\n  "))
                elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    items.append(_fast_fmt_py_sig(node, lines, skeleton=skeleton))
            if imports:
                uniq = list(dict.fromkeys(imports))
                out.append(f"imports ({len(uniq)}): " + ", ".join(uniq[:25]) + (" ..." if len(uniq) > 25 else ""))
            out.extend(items[:cap])
            if len(items) > cap:
                out.append(f"... (+{len(items) - cap} items)")
            return "\n".join(out)
        except SyntaxError as exc:
            out.append(f"[SyntaxError L{exc.lineno}: {exc.msg}]")

    if ext == ".json":
        try:
            data = json.loads(text)
            out.append(_fast_json_schema(data))
            return "\n".join(out)
        except ValueError as exc:
            out.append(f"[JSON parse error: {exc}]")

    if ext in (".csv", ".tsv"):
        delim = "\t" if ext == ".tsv" else ","
        try:
            reader = list(csv.reader(io.StringIO(text), delimiter=delim))
            if not reader:
                out.append("(empty)")
                return "\n".join(out)
            headers = reader[0]
            data_rows = reader[1:]
            out.append(f"rows={len(data_rows)}, cols={len(headers)}")
            for idx, h in enumerate(headers[:cap]):
                sample = [r[idx] for r in data_rows[:25] if idx < len(r)]
                out.append(f"  [{idx}] {h}: {_fast_sample_type(sample)}")
            if len(headers) > cap:
                out.append(f"... (+{len(headers) - cap} cols)")
            return "\n".join(out)
        except csv.Error as exc:
            out.append(f"[CSV error: {exc}]")

    if ext in (".html", ".htm"):
        parser = _FastHtmlOutlineParser()
        try:
            parser.feed(text)
        except (ValueError, AssertionError):
            pass
        if parser.title.strip():
            title_txt = re.sub(r"\s+", " ", parser.title).strip()[:120]
            out.append(f"title: {title_txt}")
        for h in parser.headings[:25]:
            out.append(f"  {h}")
        for fm in parser.forms[:15]:
            out.append(f"  form {fm['method']} action={fm['action']!r} inputs={fm['inputs'][:15]}")
        for i, tb in enumerate(parser.tables[:15], 1):
            out.append(f"  table#{i} rows={tb['rows']} headers={tb['headers']}")
        if parser.scripts:
            out.append(f"  scripts ({len(parser.scripts)}): " + ", ".join(parser.scripts[:15]))
        return "\n".join(out)

    if ext == ".md":
        hits = []
        for idx, ln in enumerate(lines, 1):
            if re.match(r"^\s*#{1,6}\s+\S", ln):
                hits.append(f"L{idx}: {ln.strip()[:140]}")
        out.extend(hits[:cap])
        if len(hits) > cap:
            out.append(f"... (+{len(hits) - cap} headings)")
        return "\n".join(out)

    patterns = {
        ".js": r"^\s*(?:export\s+)?(?:default\s+)?(?:async\s+)?(?:function\s+\w+|class\s+\w+|const\s+\w+\s*=\s*(?:async\s*)?\([^)]*\)\s*=>|const\s+\w+\s*=\s*function)",
        ".jsx": r"^\s*(?:export\s+)?(?:default\s+)?(?:async\s+)?(?:function\s+\w+|class\s+\w+|const\s+\w+\s*=\s*(?:async\s*)?\([^)]*\)\s*=>)",
        ".ts": r"^\s*(?:export\s+)?(?:default\s+)?(?:abstract\s+)?(?:async\s+)?(?:function\s+\w+|class\s+\w+|interface\s+\w+|type\s+\w+\s*=|enum\s+\w+|const\s+\w+\s*=\s*(?:async\s*)?\()",
        ".tsx": r"^\s*(?:export\s+)?(?:default\s+)?(?:abstract\s+)?(?:async\s+)?(?:function\s+\w+|class\s+\w+|interface\s+\w+|type\s+\w+\s*=|enum\s+\w+|const\s+\w+\s*=\s*(?:async\s*)?\()",
        ".css": r"^\s*(?:@media|@keyframes|@import|[\w.#:\[\]=,\s>*+-]+\s*\{)",
        ".yaml": r"^(?:[A-Za-z0-9_.-]+:\s*|  [A-Za-z0-9_.-]+:\s*)",
        ".yml": r"^(?:[A-Za-z0-9_.-]+:\s*|  [A-Za-z0-9_.-]+:\s*)",
        ".sql": r"^\s*(?:CREATE|ALTER|DROP|INSERT|WITH|SELECT|UPDATE|DELETE)\b",
        ".sh": r"^\s*(?:function\s+\w+|[A-Za-z_]\w*\s*\(\)\s*\{|export\s+[A-Z_][A-Z0-9_]*=)",
        ".py": r"^\s*(?:async\s+)?(?:def|class)\s+\w+",
    }
    pat = patterns.get(ext)
    if pat:
        rx = re.compile(pat, re.IGNORECASE if ext == ".sql" else 0)
        hits = []
        for idx, ln in enumerate(lines, 1):
            if rx.search(ln):
                hits.append(f"L{idx}: {ln.strip()[:160]}")
        out.extend(hits[:cap])
        if len(hits) > cap:
            out.append(f"... (+{len(hits) - cap} items)")
        return "\n".join(out)

    head_n = min(15, len(lines))
    for i in range(head_n):
        out.append(f"L{i + 1}: {lines[i][:160]}")
    if len(lines) > head_n + 10:
        out.append(f"... ({len(lines) - head_n - 10} lines omitted) ...")
        for i in range(len(lines) - 10, len(lines)):
            out.append(f"L{i + 1}: {lines[i][:160]}")
    elif len(lines) > head_n:
        for i in range(head_n, len(lines)):
            out.append(f"L{i + 1}: {lines[i][:160]}")
    return "\n".join(out)


def _fast_iter_files(root: str, file_glob: str | None = None) -> list[str]:
    if os.path.isfile(root):
        return [root]
    if not os.path.isdir(root):
        return []
    found: list[str] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in _FAST_SKIP_DIRS)
        for fname in sorted(filenames):
            if _fast_should_skip_file(fname):
                continue
            if file_glob and not (fnmatch.fnmatch(fname, file_glob) or fnmatch.fnmatch(os.path.join(dirpath, fname).replace("\\", "/"), file_glob)):
                continue
            found.append(os.path.join(dirpath, fname))
    return found


def batch_search(
    queries: list[dict[str, Any]],
    cwd: str = "/app",
    max_results: int = 40,
    max_chars: int = 8000,
) -> str:
    """Run multiple text/regex/glob/symbol searches cleanly in one stdlib call."""
    sections: list[str] = []
    total_chars = 0
    cap_res = max(1, int(max_results))
    cap_chars = max(200, int(max_chars))

    for qi, q in enumerate(queries or [], 1):
        if not isinstance(q, dict):
            continue
        qtype = str(q.get("type") or "text").strip().lower()
        pattern = str(q.get("query") or q.get("pattern") or "")
        base = q.get("path") or cwd
        if not os.path.isabs(str(base)):
            base = os.path.join(cwd, str(base))
        file_glob = q.get("glob")
        out_mode = str(q.get("output_mode") or "content").strip().lower()
        case_sens = bool(q.get("case_sensitive", False))
        ctx_n = max(0, int(q.get("context_lines", 0) or 0))
        enclosing = bool(q.get("enclosing", True))
        header = f"## Query {qi} [{qtype}] {pattern}"
        hits: list[str] = []
        file_counts: dict[str, int] = {}

        if qtype == "glob":
            for fp in _fast_iter_files(base):
                rel = os.path.relpath(fp, cwd).replace("\\", "/")
                name = os.path.basename(fp)
                if fnmatch.fnmatch(name, pattern) or fnmatch.fnmatch(rel, pattern):
                    hits.append(rel)
                    if len(hits) >= cap_res:
                        break
        elif qtype == "symbol":
            sym_re = re.compile(re.escape(pattern), 0 if case_sens else re.IGNORECASE)
            for fp in _fast_iter_files(base, file_glob):
                if not fp.endswith(".py") or _fast_is_binary(fp):
                    continue
                try:
                    with open(fp, "r", encoding="utf-8", errors="replace") as f:
                        src = f.read()
                    tree = ast.parse(src, filename=fp)
                except (OSError, SyntaxError):
                    continue
                src_lines = src.splitlines()
                rel = os.path.relpath(fp, cwd).replace("\\", "/")
                f_hits = 0
                for node in ast.walk(tree):
                    if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                        if sym_re.search(node.name):
                            f_hits += 1
                            if out_mode == "content":
                                if enclosing:
                                    sig = _fast_fmt_py_sig(node, src_lines, skeleton=True).replace("\n", "\n  ")
                                    hits.append(f"{rel}:{sig}")
                                else:
                                    hits.append(f"{rel}:L{node.lineno}: {node.name}")
                            if out_mode == "content" and len(hits) >= cap_res:
                                break
                if f_hits:
                    file_counts[rel] = f_hits
                if out_mode == "content" and len(hits) >= cap_res:
                    break
        else:
            flags = 0 if case_sens else re.IGNORECASE
            try:
                rx = re.compile(pattern if qtype == "regex" else re.escape(pattern), flags)
            except re.error as exc:
                sections.append(f"{header}\n[regex error: {exc}]")
                continue
            for fp in _fast_iter_files(base, file_glob):
                if _fast_is_binary(fp):
                    continue
                try:
                    with open(fp, "r", encoding="utf-8", errors="replace") as f:
                        flines = f.read().splitlines()
                except OSError:
                    continue
                rel = os.path.relpath(fp, cwd).replace("\\", "/")
                f_hits = 0
                for idx, ln in enumerate(flines):
                    if rx.search(ln):
                        f_hits += 1
                        if out_mode == "content" and len(hits) < cap_res:
                            if ctx_n > 0:
                                lo = max(0, idx - ctx_n)
                                hi = min(len(flines), idx + ctx_n + 1)
                                block = "\n".join(
                                    f"  {'>' if j == idx else ' '} L{j + 1}: {flines[j][:200]}"
                                    for j in range(lo, hi)
                                )
                                hits.append(f"{rel}:L{idx + 1}:\n{block}")
                            else:
                                hits.append(f"{rel}:L{idx + 1}: {ln[:220]}")
                if f_hits:
                    file_counts[rel] = f_hits
                if out_mode == "content" and len(hits) >= cap_res:
                    break

        if qtype != "glob":
            if out_mode == "files_with_matches":
                hits = list(file_counts.keys())[:cap_res]
            elif out_mode == "count":
                hits = [f"{fp}: {cnt}" for fp, cnt in list(file_counts.items())[:cap_res]]

        body = "\n".join(hits) if hits else "(no matches)"
        sec = f"{header}\n{body}"
        if total_chars + len(sec) > cap_chars:
            rem = cap_chars - total_chars
            if rem > 40:
                sections.append(sec[:rem] + "\n... [truncated]")
            break
        sections.append(sec)
        total_chars += len(sec) + 2
    return "\n\n".join(sections) if sections else "(no queries)"


def _fast_parse_slice_spec(spec: Any) -> tuple[str, int, int] | None:
    if isinstance(spec, str):
        raw = spec.strip()
        if not raw:
            return None
        path, rng = (raw.rsplit(":", 1) if ":" in raw else (raw, ""))
        if len(path) == 1 and path.isalpha() and rng.startswith(("\\", "/")):
            return raw, 1, 200
        if rng and re.match(r"^\d+(?:-\d+)?$", rng):
            if "-" in rng:
                s, e = rng.split("-", 1)
                return path, max(1, int(s)), max(int(s), int(e))
            ln = max(1, int(rng))
            return path, ln, ln
        return raw, 1, 200
    if isinstance(spec, (tuple, list)) and len(spec) >= 3:
        s = max(1, int(spec[1]))
        e = max(s, int(spec[2]))
        return str(spec[0]), s, e
    if isinstance(spec, dict) and spec.get("path"):
        s = max(1, int(spec.get("start", spec.get("start_line", 1)) or 1))
        e = max(s, int(spec.get("end", spec.get("end_line", s + 199)) or (s + 199)))
        return str(spec["path"]), s, e
    return None


def read_slices(specs: list[Any], max_chars: int = 8000) -> str:
    """Read multiple line slices from one or more files in a single capped response."""
    cap = max(200, int(max_chars))
    parts: list[str] = []
    used = 0
    for spec in specs or []:
        parsed = _fast_parse_slice_spec(spec)
        if parsed is None:
            continue
        path, start, end = parsed
        abs_p = os.path.abspath(path)
        if not os.path.isfile(abs_p):
            blk = f"=== {path}:L{start}-L{end} ===\n(Không tìm thấy tệp)"
        else:
            try:
                with open(abs_p, "r", encoding="utf-8", errors="replace") as f:
                    flines = f.read().splitlines()
                s_idx = max(0, start - 1)
                e_idx = min(len(flines), end)
                numbered = [f"L{i + 1}: {flines[i]}" for i in range(s_idx, e_idx)]
                blk = f"=== {path}:L{s_idx + 1}-L{e_idx}/{len(flines)} ===\n" + "\n".join(numbered)
            except OSError as exc:
                blk = f"=== {path}:L{start}-L{end} ===\n(Lỗi đọc: {exc})"
        if used + len(blk) > cap:
            rem = cap - used
            if rem > 40:
                parts.append(blk[:rem] + "\n... [truncated]")
            break
        parts.append(blk)
        used += len(blk) + 2
    return "\n\n".join(parts) if parts else "(no slices)"


def apply_edits(edits: list[dict[str, Any]], dry_run: bool = False) -> dict[str, Any]:
    """Atomically validate and apply multi-file overwrites or search/replace hunks."""
    errors: list[str] = []
    staged: list[tuple[str, bytes, bool, bytes | None, int]] = []
    total_hunks = 0

    for idx, item in enumerate(edits or [], 1):
        if not isinstance(item, dict) or not item.get("path"):
            errors.append(f"edit#{idx}: thiếu `path`.")
            continue
        path = str(item["path"])
        if _fast_is_protected(path):
            errors.append(f"edit#{idx}: từ chối ghi vào thư mục chỉ đọc ({path}).")
            continue
        abs_p = os.path.abspath(path)
        existed = os.path.isfile(abs_p)
        orig_bytes: bytes | None = None
        if existed:
            try:
                with open(abs_p, "rb") as f:
                    orig_bytes = f.read()
            except OSError as exc:
                errors.append(f"edit#{idx}: không đọc được {path}: {exc}")
                continue

        if "overwrite" in item or "content" in item:
            raw_new = item["overwrite"] if "overwrite" in item else item["content"]
            new_bytes = str(raw_new).encode("utf-8")
            staged.append((abs_p, new_bytes, existed, orig_bytes, 1))
            total_hunks += 1
            continue

        hunks = item.get("hunks")
        if not isinstance(hunks, list) or not hunks:
            errors.append(f"edit#{idx}: cần `overwrite` hoặc `hunks` không rỗng ({path}).")
            continue
        if not existed or orig_bytes is None:
            errors.append(f"edit#{idx}: tệp không tồn tại để áp `hunks` ({path}).")
            continue

        text = orig_bytes.decode("utf-8", errors="replace")
        applied_here = 0
        file_failed = False
        for h_idx, h in enumerate(hunks, 1):
            if not isinstance(h, dict) or "target" not in h or "replacement" not in h:
                errors.append(f"edit#{idx}.hunk#{h_idx}: thiếu `target`/`replacement` ({path}).")
                file_failed = True
                continue
            target = str(h["target"])
            replacement = str(h["replacement"])
            replace_all = bool(h.get("replace_all", False))
            if not target:
                errors.append(f"edit#{idx}.hunk#{h_idx}: `target` rỗng ({path}).")
                file_failed = True
                continue
            occ = text.count(target)
            if occ == 0:
                errors.append(f"edit#{idx}.hunk#{h_idx}: không tìm thấy `target` trong {path}.")
                file_failed = True
                continue
            if occ > 1 and not replace_all:
                errors.append(f"edit#{idx}.hunk#{h_idx}: `target` khớp {occ} chỗ trong {path} (dùng `replace_all=True` hoặc mở rộng ngữ cảnh).")
                file_failed = True
                continue
            if replace_all:
                text = text.replace(target, replacement)
                applied_here += occ
            else:
                text = text.replace(target, replacement, 1)
                applied_here += 1
        if not file_failed:
            staged.append((abs_p, text.encode("utf-8"), existed, orig_bytes, applied_here))
            total_hunks += applied_here

    if errors:
        return {"ok": False, "files_changed": [], "hunks_applied": 0, "errors": errors}
    if dry_run:
        return {
            "ok": True,
            "files_changed": [p for p, _nb, _ex, _ob, _hc in staged],
            "hunks_applied": total_hunks,
            "errors": [],
        }

    written: list[tuple[str, bool, bytes | None]] = []
    try:
        for abs_p, new_bytes, existed, orig_bytes, _hc in staged:
            parent = os.path.dirname(abs_p)
            if parent:
                os.makedirs(parent, exist_ok=True)
            with open(abs_p, "wb") as f:
                f.write(new_bytes)
            written.append((abs_p, existed, orig_bytes))
    except OSError as exc:
        rollback_errors: list[str] = []
        for wp, existed, orig_bytes in reversed(written):
            try:
                if existed and orig_bytes is not None:
                    with open(wp, "wb") as f:
                        f.write(orig_bytes)
                elif not existed and os.path.exists(wp):
                    os.remove(wp)
            except OSError as rb_exc:
                rollback_errors.append(f"rollback {wp}: {rb_exc}")
        all_errs = [f"lỗi ghi tệp: {exc}"] + rollback_errors
        return {"ok": False, "files_changed": [], "hunks_applied": 0, "errors": all_errs}

    return {
        "ok": True,
        "files_changed": [p for p, _nb, _ex, _ob, _hc in staged],
        "hunks_applied": total_hunks,
        "errors": [],
    }


__all__ = [
    "HttpSession", "load_session", "http_forms",
    "extract_tables", "discover_write_endpoints", "pager_info",
    "read_json", "write_json", "write_csv", "read_table",
    "read_xlsx_sheets", "update_xlsx_cells", "LAST_RECALC_ERRORS",
    "recalc_xlsx", "write_xlsx", "read_pdf", "read_docx", "read_xml",
    "search_files", "decode_vn_bytes", "normalize_nfc", "strip_vn_accents",
    "match_vn_entity", "parse_vn_number", "parse_vn_date", "save_plan",
    "plan_summary", "apply_plan", "ocr_index", "enum_of", "assert_enum",
    "quick_outline", "batch_search", "read_slices", "apply_edits",
]
'''
