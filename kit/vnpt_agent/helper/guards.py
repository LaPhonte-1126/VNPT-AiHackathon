"""Safety guards, error/timeout hints, routing, checkpoints, and transcript formatting."""
from __future__ import annotations

import ast
import hashlib
import json
import os
import re
import shlex
from typing import Any

from .compaction import _is_soft_api_error
from .container_kit import VNPT_KIT_PY
from .config import (
    HTML_ERROR_RE,
    LOGIN_WALL_RE,
    MAX_STEPS,
    MUTATION_KEYWORDS,
    OVERFLOW_CAT_RE,
    PDF_EXTRACT_KEYWORDS,
    PDF_PATH_RE,
    PROTECTED_DIRS,
    PY_MUTATION_RE,
    REQUIRED_TOOL_ARGS,
    URL_RE,
)


def check_missing_python_imports(
    code: str, missing_packages: set[str] | list[str] | tuple[str, ...]
) -> str | None:
    """Block unguarded imports unavailable in the current Python environment."""
    if not code or not missing_packages:
        return None
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return None

    def catches_import_error(handler: ast.ExceptHandler) -> bool:
        if handler.type is None:
            return True
        names = []
        for node in ast.walk(handler.type):
            if isinstance(node, ast.Name):
                names.append(node.id)
        return bool(set(names) & {"ImportError", "ModuleNotFoundError", "Exception"})

    guarded = set()
    def mark_executed_imports(node: ast.AST) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            return
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            guarded.add(id(node))
            return
        for child in ast.iter_child_nodes(node):
            mark_executed_imports(child)

    for node in ast.walk(tree):
        if isinstance(node, ast.Try) and any(catches_import_error(h) for h in node.handlers):
            for child in node.body:
                mark_executed_imports(child)

    missing = {str(package).strip().split(".")[0] for package in missing_packages if str(package).strip()}
    found = set()
    for node in ast.walk(tree):
        if id(node) in guarded:
            continue
        if isinstance(node, ast.Import):
            found.update(alias.name.split(".")[0] for alias in node.names if alias.name.split(".")[0] in missing)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            root = node.module.split(".")[0]
            if root in missing:
                found.add(root)
    if not found:
        return None

    alternatives = {
        "requests": "`vnpt_kit.HttpSession` / `urllib.request`",
        "httpx": "`vnpt_kit.HttpSession` / `urllib.request`",
        "aiohttp": "`vnpt_kit.HttpSession` / `urllib.request`",
        "bs4": "`vnpt_kit.html_text`, `http_forms`, `extract_tables` / `xml.etree.ElementTree`",
        "lxml": "`vnpt_kit.html_text`, `http_forms`, `extract_tables` / `xml.etree.ElementTree`",
        "pandas": "`vnpt_kit.read_xlsx_sheets`, `update_xlsx_cells` / `csv`",
        "openpyxl": "`vnpt_kit.read_xlsx_sheets`, `update_xlsx_cells` / `csv`",
        "fitz": "`pdftotext`, `pdftoppm`, `extract_vision`",
        "pypdf": "`pdftotext`, `pdftoppm`, `extract_vision`",
        "pdfplumber": "`pdftotext`, `pdftoppm`, `extract_vision`",
    }
    tips = sorted({alternatives[p] for p in found if p in alternatives})
    generic = sorted(p for p in found if p not in alternatives)
    advice = []
    if tips:
        advice.append("dÃ¹ng " + "; ".join(tips))
    if generic:
        advice.append("bá» `" + "`, `".join(generic) + "` hoáº·c thay báº±ng thÆ° viá»‡n chuáº©n Python / `vnpt_kit`")
    return f"CHáº¶N import thiáº¿u gÃ³i: `{'`, `'.join(sorted(found))}`. " + "; ".join(advice) + "."



_MOD_HINT_MAP: dict[str, str] = {
    "openpyxl": "dÃ¹ng `vnpt_kit.read_xlsx_sheets` / `update_xlsx_cells` / `write_xlsx` (thuáº§n stdlib)",
    "pypdf": "dÃ¹ng `vnpt_kit.read_pdf` (hoáº·c `pdftoppm` + `view_image` náº¿u lÃ  PDF scan)",
    "pypdf2": "dÃ¹ng `vnpt_kit.read_pdf` (hoáº·c `pdftoppm` + `view_image` náº¿u lÃ  PDF scan)",
    "fitz": "dÃ¹ng `vnpt_kit.read_pdf` (hoáº·c `pdftoppm` + `view_image` náº¿u lÃ  PDF scan)",
    "pdfminer": "dÃ¹ng `vnpt_kit.read_pdf` (hoáº·c `pdftoppm` + `view_image` náº¿u lÃ  PDF scan)",
    "pil": "dÃ¹ng `view_image` trá»±c tiáº¿p trÃªn tá»‡p áº£nh (hoáº·c `convert` CLI náº¿u cáº§n Ä‘á»•i cá»¡)",
    "pytesseract": "container khÃ´ng cÃ³ OCR python; dÃ¹ng `pdftoppm` + `view_image` (hoáº·c `read_file` trá»±c tiáº¿p)",
    "requests": "dÃ¹ng `vnpt_kit.HttpSession` (hoáº·c `urllib.request` / `curl`)",
    "pandas": "dÃ¹ng `vnpt_kit.read_table` + `csv`/`json` stdlib",
}
_MOD_NOT_FOUND_RE = re.compile(r"ModuleNotFoundError:\s*No module named ['\"]([^'\"]+)['\"]")


_VNPT_KIT_API_CACHE: str | None = None


def _vnpt_kit_api_summary() -> str:
    """Derive public function and HttpSession method names directly from VNPT_KIT_PY."""
    global _VNPT_KIT_API_CACHE
    if _VNPT_KIT_API_CACHE is not None:
        return _VNPT_KIT_API_CACHE
    funcs: list[str] = []
    hs_methods: list[str] = []
    try:
        tree = ast.parse(VNPT_KIT_PY)
        for node in tree.body:
            if isinstance(node, ast.FunctionDef) and not node.name.startswith("_"):
                funcs.append(node.name)
            elif isinstance(node, ast.Assign):
                for tgt in node.targets:
                    if isinstance(tgt, ast.Name) and not tgt.id.startswith("_") and not tgt.id.isupper():
                        funcs.append(tgt.id)
            elif isinstance(node, ast.ClassDef) and node.name == "HttpSession":
                for sub in node.body:
                    if isinstance(sub, ast.FunctionDef) and not sub.name.startswith("_"):
                        hs_methods.append(sub.name)
    except SyntaxError:
        pass
    seen: set[str] = set()
    uniq_funcs = [f for f in funcs if not (f in seen or seen.add(f))]
    hs_seen: set[str] = set()
    uniq_hs = [m for m in hs_methods if not (m in hs_seen or hs_seen.add(m))]
    part = ", ".join(f"`{f}`" for f in uniq_funcs)
    if uniq_hs:
        hs_part = "/".join(f"`{m}`" for m in uniq_hs)
        part += f", `HttpSession` ({hs_part})"
    _VNPT_KIT_API_CACHE = part or "`HttpSession`, `read_table`, `read_pdf`"
    return _VNPT_KIT_API_CACHE


def _error_hint(combined: str) -> str:
    """Return a concise 1-line recovery hint for known missing-package/tool failures."""
    m = _MOD_NOT_FOUND_RE.search(combined or "")
    if m:
        mod = m.group(1).split(".")[0].strip()
        tip = _MOD_HINT_MAP.get(mod.lower())
        if tip:
            return f"\nGá»¢I Ã THAY `{mod}`: khÃ´ng cÃ³ gÃ³i nÃ y trong container â€” hÃ£y {tip}."
    cl = (combined or "").lower()
    if ("/flatedecode" in cl or "b'%pdf-'" in cl or "'%pdf-'" in cl) and not ("read_pdf" in cl or "extract_vision" in cl):
        return "\nGá»¢I Ã PDF: dÃ¹ng `vnpt_kit.read_pdf(path)` hoáº·c `extract_vision(paths=[...])` thay vÃ¬ tá»± phÃ¢n tÃ­ch object PDF thÃ´."
    if "415" in cl and ("status=415" in cl or "http 415" in cl or "unsupported media type" in cl or "application/json" in cl or "dáº¡ng json" in cl):
        return "\nGá»¢I Ã HTTP 415: hÃ£y dÃ¹ng `post_json`/`put_json`/`patch_json` Ä‘á»ƒ gá»­i JSON vá»›i `Content-Type: application/json`, khÃ´ng dÃ¹ng `post_form`/`data=`."
    if re.search(r"(?:status(?:_code)?\s*[=:]\s*405|http\s*405|method\s+not\s+allowed)", cl):
        return "\nGá»¢I Ã HTTP 405: kiá»ƒm tra header `Allow`; dÃ¹ng `discover_write_endpoints`/`http_forms` Ä‘á»ƒ tÃ¬m method Ä‘Æ°á»£c há»— trá»£, khÃ´ng Ä‘oÃ¡n HTTP verb."
    if ("incorrect header check" in cl or "invalid code lengths" in cl or "error -3 while decompressing" in cl) and any(k in cl for k in ("pdf", "flate", "stream", "zlib")):
        return "\nGá»¢I Ã PDF: dá»«ng giáº£i nÃ©n zlib/Flate thá»§ cÃ´ng; gá»i trá»±c tiáº¿p `extract_vision(paths=[...])` Ä‘á»ƒ trÃ­ch xuáº¥t PDF."
    if "keyerror" in cl and ("csv.dictreader" in cl or re.search(r"dict_keys\(\[[^\]]*['\"][^'\"]*[;\t][^'\"]*['\"]", cl)):
        return "\nGá»¢I Ã CSV: dÃ¹ng `vnpt_kit.read_table(path)` Ä‘á»ƒ tá»± nháº­n dáº¥u phÃ¢n cÃ¡ch `;`/tab/`,` vÃ  mÃ£ hÃ³a tiáº¿ng Viá»‡t."
    if "tesseract" in cl and ("not found" in cl or "no such file" in cl):
        return "\nGá»¢I Ã OCR: container khÃ´ng cÃ³ `tesseract` â€” dÃ¹ng `pdftoppm` + `view_image` (hoáº·c `read_file` trá»±c tiáº¿p)."
    if "syntaxerror" in cl and 'file "<string>"' in cl:
        return "\nGá»¢I Ã: TrÃ¡nh nhÃ©t Python nhiá»u dÃ²ng vÃ o `python3 -c` (dá»… vá»¡ dáº¥u ngoáº·c). HÃ£y dÃ¹ng `exec_python` hoáº·c `write_file(path='/tmp/run.py', content=..., verify_cmd='python3 /tmp/run.py')`."
    if "extract_vision" in cl and any(k in cl for k in ("importerror", "modulenotfounderror", "cannot import")):
        return "\nGá»¢I Ã `extract_vision`: `extract_vision` lÃ  **tool gá»i trá»±c tiáº¿p cá»§a agent** (khÃ´ng pháº£i module Python trong container) â€” hÃ£y gá»i tool `extract_vision(paths=[...])` trá»±c tiáº¿p thay vÃ¬ import."
    if ("module 'vnpt_kit' has no attribute" in cl) or ("cannot import name" in cl and "from 'vnpt_kit'" in cl):
        return f"\nGá»¢I Ã `vnpt_kit`: hÃ m cÃ³ sáºµn (tá»± sinh tá»« mÃ£ nguá»“n) gá»“m {_vnpt_kit_api_summary()}."
    if any(k in cl for k in ("status=501", "khÃ´ng cÃ³ thao tÃ¡c nÃ y", "khÃ´ng cÃ³ tÃ i nguyÃªn nÃ y")):
        return "\nGá»¢I Ã API: endpoint vá»«a gá»i khÃ´ng tá»“n táº¡i/chÆ°a há»— trá»£ â€” dá»«ng Ä‘oÃ¡n Ä‘Æ°á»ng dáº«n REST; kiá»ƒm tra `discover_write_endpoints`/`http_forms` hoáº·c handler trong JS trÆ°á»›c khi ghi."
    if "[vnpt_kit warn]" in cl and re.search(r"status(?:_code)?\s*[=:]\s*(?:400|404)\b", cl):
        return "\nGá»¢I Ã HTTP 400/404: kiá»ƒm tra URL hÃ nh Ä‘á»™ng vÃ  trÆ°á»ng báº¯t buá»™c/CSRF trá»±c tiáº¿p tá»« HTML tháº­t qua `http_forms(html)` hoáº·c `discover_write_endpoints(html)` thay vÃ¬ Ä‘oÃ¡n URL REST."
    return ""


def _timeout_hint(cmd: str, rc: int) -> str:
    if rc != 124:
        return ""
    cmd_l = cmd.lower()
    if any(kw in cmd_l for kw in PDF_EXTRACT_KEYWORDS):
        return (
            "\nGá»¢I Ã TIMEOUT PDF: Tá»‡p PDF bá»‹ treo khi trÃ­ch text (cÃ³ thá»ƒ quÃ¡ náº·ng hoáº·c lá»—i cáº¥u trÃºc). "
            "Dá»ªNG thá»­ láº¡i `pdftotext`/`pypdf`/`pdfplumber`; hÃ£y kiá»ƒm tra kÃ­ch thÆ°á»›c báº±ng `ls -lh`, "
            "sau Ä‘Ã³ thá»­ `pdftoppm -f 1 -l 3 -r 100` + `view_image` hoáº·c chuyá»ƒn sang pháº§n dá»¯ liá»‡u khÃ¡c."
        )
    if any(kw in cmd_l for kw in MUTATION_KEYWORDS):
        return (
            "\nCáº¢NH BÃO TIMEOUT POST/GHI: Lá»‡nh ghi dá»¯ liá»‡u bá»‹ quÃ¡ giá» â€” cÃ³ thá»ƒ mÃ¡y chá»§ ÄÃƒ xá»­ lÃ½ xong hoáº·c Ä‘ang ngháº½n. "
            "HÃƒY kiá»ƒm tra láº¡i danh sÃ¡ch/tráº¡ng thÃ¡i báº±ng GET trÆ°á»›c khi gá»­i láº¡i Ä‘á»ƒ trÃ¡nh táº¡o trÃ¹ng."
        )
    return ""


HTTP_METHOD_RE = re.compile(r"(?:-X|--request)\s+['\"]?(POST|PUT|PATCH|DELETE)['\"]?", re.IGNORECASE)
CURL_DATA_RE = re.compile(r"(?:-d|--data|--data-raw|--data-binary|--data-urlencode)\s+(?:'([^']*)'|\"([^\"]*)\"|(\S+))")


def _mutation_fingerprint(cmd: str) -> str | None:
    """Build a deterministic fingerprint for HTTP mutation commands (POST/PUT/PATCH/DELETE)."""
    m_url = URL_RE.search(cmd)
    if not m_url:
        return None
    m_method = HTTP_METHOD_RE.search(cmd)
    data_parts = [next(g for g in m.groups() if g is not None) for m in CURL_DATA_RE.finditer(cmd)]
    if not m_method and not data_parts:
        return None
    if any(part.strip().startswith("$") or part.strip().startswith("@") for part in data_parts):
        return None
    # Bypass duplicate fingerprint when payload is a dynamic shell variable or @file reference.
    if any(part.strip().startswith("$") or part.strip().startswith("@") for part in data_parts):
        return None
    method = (m_method.group(1) if m_method else "POST").upper()
    url = m_url.group(0).rstrip("'\")")
    norm_parts: list[str] = []
    for part in data_parts:
        ps = part.strip()
        if ps.startswith(("{", "[")):
            try:
                norm_parts.append(json.dumps(json.loads(ps), sort_keys=True, ensure_ascii=False, separators=(",", ":")))
                continue
            except Exception:
                pass
        norm_parts.append(part)
    payload = "&".join(norm_parts)
    raw = f"{method}|{url}|{payload}"
    return hashlib.sha1(raw.encode("utf-8", "ignore")).hexdigest()[:16]


def _extract_pdf_paths(cmd: str) -> list[str]:
    return [m.group(0).strip().lower() for m in PDF_PATH_RE.finditer(cmd)]


def _should_block_pdf_retry(cmd: str, failed_pdfs: set[str], global_pdf_tripped: bool) -> bool:
    cmd_l = cmd.lower()
    if "get_pixmap" in cmd_l or "pdftoppm" in cmd_l:
        return False
    if not any(kw in cmd_l for kw in PDF_EXTRACT_KEYWORDS):
        return False
    if global_pdf_tripped:
        return True
    paths = _extract_pdf_paths(cmd)
    return any(p in failed_pdfs for p in paths)


def _is_soft_html_or_api_error(rc: int, text: str) -> bool:
    """Detect API/HTML failures that exit 0 (short JSON errors or HTML error/login pages)."""
    if rc != 0:
        return False
    if _is_soft_api_error(rc, text):
        return True
    s = (text or "").strip()
    if not s:
        return False
    head = s[:2500]
    return bool(HTML_ERROR_RE.search(head) or LOGIN_WALL_RE.search(head))


def _checkpoint_prompt(
    step_idx: int,
    *,
    is_gui: bool,
    out_check: str = "",
    has_mutations: bool = False,
) -> str | None:
    if is_gui:
        return (
            f"[RÃ€ SOÃT GUI BÆ¯á»šC {step_idx}/{MAX_STEPS}] áº¢nh cÅ© Ä‘Ã£ Ä‘Æ°á»£c rÃºt gá»n. HÃ£y xem láº¡i áº£nh má»›i nháº¥t, "
            "Ä‘á»‘i chiáº¿u má»¥c `GUI khÃ´ng Ä‘á»•i/láº·p` vÃ  `[TÃ³m táº¯t Ä‘Ã£ lÃ m]` á»Ÿ cuá»‘i prompt Ä‘á»ƒ KHÃ”NG láº·p láº¡i tá»a Ä‘á»™/phÃ­m cÅ©; "
            'lÆ°u ngay cÃ¡c mÃ£ phiáº¿u/sá»‘ liá»‡u Ä‘Ã£ Ä‘á»c vÃ  tráº¡ng thÃ¡i Ä‘Ã£ xá»­ lÃ½ báº±ng `pin_fact(key="gui_state", ...)` trÆ°á»›c khi tiáº¿p tá»¥c.'
        )
    if has_mutations:
        return None
    if "NO_OUTPUT_DIR" in out_check or "(rá»—ng)" in out_check:
        return (
            f"[RÃ€ SOÃT BÆ¯á»šC {step_idx}/{MAX_STEPS}] ChÆ°a cÃ³ tá»‡p Ä‘áº§u ra trong `/app/output/` "
            "vÃ  chÆ°a cÃ³ thao tÃ¡c ghi dá»¯ liá»‡u thÃ nh cÃ´ng. HÃ£y tá»•ng há»£p dá»¯ liá»‡u Ä‘Ã£ cÃ³, "
            "bá» qua nhÃ¡nh phá»¥ vÃ  chá»‘t phÆ°Æ¡ng Ã¡n hoÃ n thÃ nh trong 15 bÆ°á»›c tá»›i."
        )
    return None


def _attach_index_block(messages: list[dict[str, Any]], index_block: str) -> list[dict[str, Any]]:
    """Attach the transient WorkspaceIndex without creating consecutive trailing user messages."""
    if not index_block:
        return list(messages)
    if messages and messages[-1].get("role") == "user":
        last = messages[-1]
        merged = dict(last)
        content = last.get("content")
        if isinstance(content, list):
            merged["content"] = [*content, {"type": "text", "text": index_block}]
        elif isinstance(content, str):
            merged["content"] = f"{content}\n\n{index_block}" if content else index_block
        else:
            merged["content"] = index_block if content is None else f"{content}\n\n{index_block}"
        return [*messages[:-1], merged]
    return [*messages, {"role": "user", "content": index_block}]

def _format_transcript_entry(step_idx: int, fn_name: str, args: dict[str, Any], result_text: str) -> str:
    """Serialize one tool execution as a compact single-line JSONL record for in-container lookup."""
    compact_args: dict[str, Any] = {}
    for k, v in (args or {}).items():
        if k == "content" and isinstance(v, str) and len(v) > 240:
            compact_args[k] = f"<{len(v)} chars>"
        elif isinstance(v, str) and len(v) > 400:
            compact_args[k] = v[:400] + "â€¦"
        else:
            compact_args[k] = v
    out_clip = (
        result_text
        if len(result_text) <= 8000
        else f"{result_text[:8000]} (Ä‘Ã£ cáº¯t 8000/{len(result_text)} kÃ½ tá»±)"
    )
    return json.dumps(
        {"step": step_idx, "tool": fn_name, "args": compact_args, "out": out_clip},
        ensure_ascii=False,
    )

def _is_protected_path(path: str) -> bool:
    """Fast local check rejecting direct writes into protected source directories."""
    norm = os.path.normpath((path or "").replace("\\", "/")).replace("\\", "/")
    return any(norm == d or norm.startswith(d + "/") for d in PROTECTED_DIRS)


def _mutation_fingerprint_v4(cmd: str) -> str | None:
    """Deterministic fingerprint covering both curl and Python HTTP mutation commands."""
    fp = _mutation_fingerprint(cmd)
    if fp:
        return fp
    m = PY_MUTATION_RE.search(cmd or "")
    if not m:
        return None
    norm_cmd = re.sub(r"\s+", " ", (cmd or "").strip())
    return "py_" + hashlib.sha1(norm_cmd.encode("utf-8", "ignore")).hexdigest()[:13]


X11_KILL_RE = re.compile(
    r"\b(?:pkill|killall)\b[^;\n|&]*\bxvfb\b"
    r"|\bkill\b[^;\n|&]*(?:pgrep|pidof)[^;\n|&]*\bxvfb\b"
    r"|\b(?:pgrep|pidof)\b[^;\n|&]*\bxvfb\b[^;\n]*\|\s*xargs\b[^;\n]*\bkill\b"
    r"|\brm\b[^;\n|&]*(?:/tmp/\.X[\d*\[\]?]*-lock|/tmp/\.X11-unix(?:/|\b))",
    re.IGNORECASE,
)
OVERFLOW_CAT_RE = re.compile(r"\bcat\s+(/tmp/work/outputs/cmd_\d+\.txt)")

RAW_SESSION_CURL_RE = re.compile(
    r"(?:^|&&|\|\||[;|]|\$\(|`)[ \t]*"
    r"curl(?:[ \t]+|$)[^\n]*?"
    r"(?:^|[ \t])(?:-b|--cookie)(?:[ \t]*=[ \t]*|[ \t]+)"
    r"[\"']?/app/\.session(?:[\"']|[ \t]|$)",
    re.IGNORECASE | re.MULTILINE,
)


def _is_raw_session_curl_command(cmd: str) -> bool:
    """Detect raw-session curl only in shell command positions, outside quotes."""
    segments: list[str] = []
    start = 0
    quote = ""
    i = 0
    while i < len(cmd or ""):
        ch = cmd[i]
        if quote:
            if ch == quote:
                quote = ""
            i += 1
            continue
        if ch in ("'", '"'):
            quote = ch
            i += 1
            continue
        if ch in ("\n", ";", "|", "&") or (ch == "$" and i + 1 < len(cmd) and cmd[i + 1] == "(") or ch == "`":
            segments.append(cmd[start:i])
            if ch == "$":
                i += 2
            elif ch == "`":
                i += 1
            else:
                i += 1
                if i < len(cmd) and cmd[i] in ("|", "&"):
                    i += 1
            start = i
            continue
        i += 1
    segments.append(cmd[start:])

    for segment in segments:
        stripped = segment.strip()
        if not stripped:
            continue
        try:
            tokens = shlex.split(stripped, posix=True)
        except ValueError:
            tokens = stripped.split()
        if not tokens or tokens[0].lower() != "curl":
            continue
        for idx, token in enumerate(tokens[1:], start=1):
            normalized = token.strip("\"'")
            if normalized in ("-b", "--cookie"):
                if idx + 1 < len(tokens) and tokens[idx + 1].strip("\"'") == "/app/.session":
                    return True
            if normalized in ("-b=/app/.session", "--cookie=/app/.session"):
                return True
            if normalized.startswith("-b") and normalized[2:].strip("=") == "/app/.session":
                return True
            if normalized.startswith("--cookie") and normalized[len("--cookie"):].strip("=") == "/app/.session":
                return True
    return False


def _raw_session_curl_hint() -> str:
    return (
        "CHáº¶N `curl` dÃ¹ng sai cookie jar: `/app/.session` lÃ  raw `Cookie:` header, khÃ´ng pháº£i Netscape cookie jar. "
        "HÃ£y dÃ¹ng `curl -H \"Cookie: $(cat /app/.session)\"` hoáº·c "
        "`vnpt_kit.HttpSession.from_session_file('/app/.session')`."
    )


def _check_bash_guards(
    cmd: str,
    failed_pdf_paths: set[str],
    global_pdf_tripped: bool,
    completed_mutation_fps: set[str],
    uncertain_mutation_fps: set[str],
) -> tuple[str | None, str | None]:
    """Return (blocked_message, mutation_fp) for run_bash / run_parallel / start_job."""
    if _is_raw_session_curl_command(cmd):
        return _raw_session_curl_hint(), None
    scan = _strip_shell_comments_and_quotes(cmd)
    if X11_KILL_RE.search(scan):
        return (
            "CHáº¶N Táº®T Xvfb / XÃ“A LOCK X11: giáº¿t `Xvfb` hoáº·c xÃ³a `/tmp/.X*-lock` sáº½ lÃ m cháº¿t á»©ng dá»¥ng GUI Ä‘ang cháº¡y. "
            "HÃ£y giá»¯ nguyÃªn `DISPLAY` vÃ  dÃ¹ng `x11_gui` trá»±c tiáº¿p (hoáº·c `xdotool getactivewindow`).",
            None,
        )
    if OVERFLOW_CAT_RE.search(scan):
        return "CHáº¶N Láº¶P `cat /tmp/work/outputs/cmd_*.txt`: hÃ£y dÃ¹ng `read_file` kÃ¨m `start_line`/`query`.", None
    if _should_block_pdf_retry(cmd, failed_pdf_paths, global_pdf_tripped):
        return "CHáº¶N Cá»¨NG THá»¬ Láº I PDF Bá»Š TREO: hÃ£y dÃ¹ng `read_file` trÃªn file PDF Ä‘á»ƒ tá»± chuyá»ƒn OCR.", None
    mut_fp = _mutation_fingerprint_v4(cmd)
    if mut_fp and mut_fp in completed_mutation_fps:
        return "CHáº¶N Gá»¬I TRÃ™NG THAO TÃC GHI: phÆ°Æ¡ng thá»©c/URL/dá»¯ liá»‡u trÃ¹ng thao tÃ¡c Ä‘Ã£ thÃ nh cÃ´ng trÆ°á»›c Ä‘Ã³.", mut_fp
    if mut_fp and mut_fp in uncertain_mutation_fps:
        return "CHáº¶N Gá»¬I Láº I SAU TIMEOUT: hÃ£y cháº¡y `GET` kiá»ƒm tra tráº¡ng thÃ¡i trÆ°á»›c khi gá»­i láº¡i.", mut_fp
    return None, mut_fp


def _check_python_guards(
    code: str,
    failed_pdf_paths: set[str],
    global_pdf_tripped: bool,
) -> str | None:
    """Shared safety checks for exec_python so Python scripts cannot bypass bash guards."""
    code_scan = "\n".join(line for line in (code or "").splitlines() if not line.strip().startswith("#"))
    if _is_raw_session_curl_command(code):
        return _raw_session_curl_hint()
    if X11_KILL_RE.search(code_scan):
        return (
            "CHáº¶N Táº®T Xvfb / XÃ“A LOCK X11 TRONG PYTHON: khÃ´ng gá»i `pkill Xvfb`, `kill $(pgrep Xvfb)` hay xÃ³a `/tmp/.X*-lock` "
            "â€” hÃ£y giá»¯ nguyÃªn `DISPLAY` vÃ  dÃ¹ng `x11_gui` trá»±c tiáº¿p."
        )
    if OVERFLOW_CAT_RE.search(code_scan):
        return "CHáº¶N Láº¶P `cat /tmp/work/outputs/cmd_*.txt` trong Python: hÃ£y dÃ¹ng `read_file` kÃ¨m `start_line`/`query` hoáº·c má»Ÿ tá»‡p cÃ³ lá»c dÃ²ng."
    if _should_block_pdf_retry(code, failed_pdf_paths, global_pdf_tripped):
        return "CHáº¶N Cá»¨NG THá»¬ Láº I PDF Bá»Š TREO TRONG PYTHON: file PDF nÃ y tá»«ng treo (rc=124). HÃ£y dÃ¹ng `extract_vision` Ä‘á»ƒ OCR trá»±c tiáº¿p."
    return None


def _result_gist(text: str, limit: int = 48) -> str:
    """Compact 1-line result snippet for action ledger (0 LLM tokens)."""
    lines = [ln.strip() for ln in (text or "").splitlines() if ln.strip()]
    if lines and lines[0].startswith("exit_code=") and len(lines) > 1:
        lines = lines[1:]
    s = re.sub(r"\s+", " ", " | ".join(lines[:2])).strip()
    return (s[:limit - 1] + "â€¦") if len(s) > limit else s


def _is_truncated_v4(finish_reason: str | None, fn_name: str, args: dict[str, Any]) -> bool:
    if finish_reason == "length":
        return True
    if fn_name == "pin_fact" and bool(args.get("delete")):
        return not str(args.get("key", "")).strip()
    req = REQUIRED_TOOL_ARGS.get(fn_name)
    if req and not str(args.get(req, "")).strip():
        return True
    if fn_name == "edit_file":
        raw_edits = args.get("edits")
        has_edits = isinstance(raw_edits, list) and len(raw_edits) > 0 and all(
            isinstance(e, dict) and str(e.get("target", "")) for e in raw_edits
        )
        if not has_edits and not str(args.get("target", "")):
            return True
    if fn_name == "extract_vision":
        paths = args.get("paths")
        if not isinstance(paths, list) or not any(isinstance(p, str) and p.strip() for p in paths):
            return True
    if fn_name == "run_parallel":
        cmds = args.get("commands")
        if not isinstance(cmds, list) or not cmds:
            return True
    return False


def format_mutation_receipts(raw_jsonl: str, limit: int = 8) -> str:
    """Summarize `/tmp/work/writes.jsonl` receipts concisely for prompt grounding."""
    if not raw_jsonl or not raw_jsonl.strip():
        return ""
    rows: list[dict[str, Any]] = []
    for line in raw_jsonl.splitlines():
        s = line.strip()
        if not s:
            continue
        try:
            obj = json.loads(s)
        except ValueError:
            continue
        if isinstance(obj, dict):
            rows.append(obj)
    if not rows:
        return ""
    lines = ["[BIÃŠN LAI GHI Dá»® LIá»†U Gáº¦N NHáº¤T]"]
    for rec in rows[-max(1, limit):]:
        step = rec.get("step", "?")
        method = str(rec.get("method") or rec.get("op") or "WRITE").upper()
        target = str(rec.get("url") or rec.get("target") or rec.get("path") or rec.get("cmd") or "")[:90]
        status = rec.get("status")
        if status is None:
            status = rec.get("rc", "ok" if rec.get("ok") else "?")
        note = str(rec.get("note") or rec.get("summary") or rec.get("id") or "").strip()[:80]
        suffix = f" ({note})" if note else ""
        lines.append(f"- [b{step}] {method} {target} -> {status}{suffix}")
    return "\n".join(lines)


def normalize_python_code_hash(code: str) -> str:
    """Compute SHA-256 of Python code after normalizing line endings, blank lines, and trailing spaces."""
    norm_lines = [
        re.sub(r"[ \t]+$", "", ln)
        for ln in str(code or "").replace("\r\n", "\n").replace("\r", "\n").splitlines()
        if ln.strip()
    ]
    return hashlib.sha256("\n".join(norm_lines).encode("utf-8", "ignore")).hexdigest()


def count_2xx_writes(raw_mut_lines: list[str]) -> int:
    """Count `/tmp/work/writes.jsonl` entries whose HTTP status is strictly 2xx."""
    cnt = 0
    for ln in raw_mut_lines:
        s = str(ln or "").strip()
        if not s:
            continue
        try:
            rec = json.loads(s)
        except ValueError:
            continue
        if not isinstance(rec, dict):
            continue
        st = rec.get("status")
        if isinstance(st, int) and 200 <= st < 300 and rec.get("ok") is not False:
            cnt += 1
    return cnt


def check_exec_python_idempotency(
    code: str,
    succeeded_write_hashes: set[str],
    warned_hashes: set[str],
) -> tuple[str, str | None]:
    """Soft-block once when `exec_python` re-runs the exact code hash that already produced HTTP 2xx writes."""
    code_hash = normalize_python_code_hash(code)
    if code_hash in succeeded_write_hashes and code_hash not in warned_hashes:
        warned_hashes.add(code_hash)
        return (
            code_hash,
            "Cáº¢NH BÃO IDEMPOTENCY (cháº·n má»m 1 láº§n): script `exec_python` nÃ y trÃ¹ng há»‡t mÃ£ láº§n cháº¡y trÆ°á»›c "
            "Ä‘Ã£ ghi HTTP 2xx vÃ o `/tmp/work/writes.jsonl`. HÃ£y kiá»ƒm tra `/tmp/work/writes.jsonl` hoáº·c read-back "
            "trÆ°á»›c khi gá»­i láº¡i Ä‘á»ƒ trÃ¡nh ghi trÃ¹ng; náº¿u cháº¯c cháº¯n cáº§n cháº¡y láº¡i, gá»i láº¡i láº§n ná»¯a hoáº·c sá»­a script.",
        )
    return code_hash, None



def _strip_shell_comments_and_quotes(cmd):
    out = []
    i = 0
    n = len(cmd or "")
    quote = ""
    while i < n:
        ch = cmd[i]
        if quote:
            if ch == quote:
                quote = ""
            i += 1
            continue
        if ch in ("'", '"'):
            quote = ch
            i += 1
            continue
        if ch == "#":
            while i < n and cmd[i] != chr(10):
                i += 1
            continue
        out.append(ch)
        i += 1
    return "".join(out)
