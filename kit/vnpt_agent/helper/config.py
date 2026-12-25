"""Shared constants and limits for the VNPT Track 2 agent harness."""
from __future__ import annotations

import re

MAX_TOOL_OUT_CHARS = 8000
MAX_SAVED_OUTPUT_CHARS = 20_000_000
MAX_STEPS = 75
TASK_SOFT_BUDGET_SEC = 540
MAX_HISTORY_CHARS = 38000
STEP_WARN_AT = 55
RATE_LIMIT_BACKOFF_SEC = (3.0, 6.0, 12.0, 20.0, 30.0)
POLICY_KEYWORDS = ("quy_che", "quy_uoc", "huong_dan", "phu_luc", "dieu_chinh", "yeu_cau", "mau_nhap", ".pdf")
MUTATION_KEYWORDS = (
    "-x post", "-x put", "-x delete", "-x patch",
    "requests.post", "requests.put", "requests.delete", "requests.patch",
    "method='post'", 'method="post"', "method='put'", 'method="put"',
    "method='delete'", 'method="delete"', "method='patch'", 'method="patch"',
    "urllib.request.request",
)
BINARY_IMAGE_EXTS = (".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp")
BINARY_SHEET_EXTS = (".xlsx", ".xls")
SCHEMA_CMD_KEYWORDS = ("columns", "sheetnames", "total_lines", "chênh lệch", "encoding", "tcvn", "vni", "<form", "csrf")
PIN_FACT_MAX_CHARS = 1200
NOISE_CMD_PREFIXES = ("ls ", "ls\n", "wc ", "which ", "pwd", "file ", "stat ")
REQUIRED_TOOL_ARGS = {
    "run_bash": "command",
    "read_file": "path",
    "write_file": "path",
    "view_image": "path",
    "pin_fact": "fact",
}
PROTECTED_DIRS = ("/app/files", "/app/du_lieu_cu", "/app/backup")
OVERFLOW_CAT_RE = re.compile(r"\bcat\s+(/tmp/work/outputs/cmd_\d+\.txt)")
API_ERR_OUT_RE = re.compile(r'("error"\s*:|"errors"\s*:|không có thao tác|method not allowed|404 not found|401 unauthorized|403 forbidden|invalid_action)', re.IGNORECASE)


REQUIRED_TOOL_ARGS_V3 = {
    **REQUIRED_TOOL_ARGS,
    "edit_file": "path",
}
CHECKPOINT_STEPS = (25, 40)
COMPLEX_KEYWORDS_V3 = (
    "đối chiếu", "xếp lịch", "ưu tiên", "quy chế", "thứ tự", "hoàn tiền", "hủy", "đổi đơn", "b2b", "dự thầu",
    "chấm công", "bảng lương", "thuế", "kiểm kê", "phiếu chi", "bảng mã", "tcvn", "vni",
)
URL_RE = re.compile(r"https?://[^\s'\"<>]+", re.IGNORECASE)
HTML_ERROR_RE = re.compile(
    r"<title>\s*(?:không tìm thấy|lỗi)\b"
    r"|404\s+not\s+found"
    r"|500\s+internal\s+server\s+error"
    r"|403\s+forbidden"
    r"|502\s+bad\s+gateway",
    re.IGNORECASE,
)


PDF_EXTRACT_KEYWORDS = ("pdftotext", "pypdf", "pdfplumber", "fitz", "pymupdf", "read_pdf")
PDF_PATH_RE = re.compile(r"[^\s'\"<>]+\.pdf\b", re.IGNORECASE)
LOGIN_WALL_RE = re.compile(
    r"<form[^>]*action=['\"]?[^'\"]*(?:login|dang-?nhap|signin|auth)"
    r"|<title>[^<]*(?:đăng nhập|login|sign\s*in)[^<]*</title>[\s\S]{0,2000}<input[^>]+type=['\"]?password['\"]?",
    re.IGNORECASE,
)
FINALIZE_RESERVE_SEC = 480
GUI_FINALIZE_RESERVE_SEC = 420
FINALIZE_STEP_AT = 64
GUI_PREFER_PRO = False
GUI_AMBER_BUDGET_SEC = 390
GUI_RED_BUDGET_SEC = 480
GUI_MAX_WAIT_SEC = 0.6

REQUIRED_TOOL_ARGS_V4 = {
    **REQUIRED_TOOL_ARGS_V3,
    "start_job": "command",
    "kill_job": "job_id",
    "exec_python": "code",
    "extract_vision": "paths",
}
JOB_DIR = "/tmp/work/jobs"
TRANSCRIPT_PATH = "/tmp/work/history.jsonl"

PY_MUTATION_RE = re.compile(
    r"\b(?:requests\.(post|put|patch|delete)|post_form|post_json|method\s*=\s*['\"](POST|PUT|PATCH|DELETE)['\"])",
    re.IGNORECASE,
)
HTTP_READ_RE = re.compile(
    r"\b(?:curl|requests\.get|urllib\.request\.urlopen|http_get|\.get_json|\.get\()",
    re.IGNORECASE,
)
