"""Kỹ năng progressive-disclosure cho lập kế hoạch tác vụ VNPT agent."""
from __future__ import annotations

from pathlib import Path

SKILL_KEYS: tuple[str, ...] = ("web_api", "files_vn", "ocr", "gui")

_WEB_HINTS = ("http://", "https://")
_FILE_EXTS = (".xlsx", ".xls", ".csv", ".docx", ".xml", ".json", ".log", ".txt", ".pdf")
_OCR_EXTS = (".pdf", ".png", ".jpg", ".jpeg", ".webp", ".gif")

_SKILLS_DIR = Path(__file__).resolve().parent / "skills"


def _load_skill_text(name: str) -> str:
    return (_SKILLS_DIR / f"{name}.md").read_text(encoding="utf-8")


# Nội dung kỹ năng ở skills/*.md (dễ đọc/sửa). Giữ tham chiếu chữ ký: vnpt_kit.download(...)
_SKILL_TEXTS: dict[str, str] = {name: _load_skill_text(name) for name in SKILL_KEYS}


def select_skills(*, has_web: bool, gui_backend: str, app_files: list[str], probe_text: str, instruction: str) -> list[str]:
    text = f"{probe_text} {instruction}".lower()
    instr = instruction.lower()
    web_hint = any(h in text for h in _WEB_HINTS)
    strict_web = any(h in instr for h in ("http://", "https://", "api", "endpoint"))
    keys: list[str] = []
    if (has_web or web_hint) and not (gui_backend == "gui_api" and not strict_web):
        keys.append("web_api")
    if any(str(f).lower().endswith(_FILE_EXTS) for f in app_files) or any(ext in text for ext in _FILE_EXTS):
        keys.append("files_vn")
    if any(str(f).lower().endswith(_OCR_EXTS) for f in app_files) or any(ext in text for ext in _OCR_EXTS):
        keys.append("ocr")
    if gui_backend:
        keys.append("gui")
    return keys


def render_skill_block(skill_keys: list[str], *, gui_backend: str = "") -> str:
    wanted = set(skill_keys)
    ordered = [k for k in SKILL_KEYS if k in wanted]
    blocks = [_SKILL_TEXTS[k] for k in ordered]
    if "gui" in ordered:
        mode_line = "HTTP gui.local:8000" if gui_backend == "gui_api" else "X11 xdotool"
        blocks = [
            block.replace("{GUI_MODE}", mode_line)
            if block.startswith("[SKILL: gui]")
            else block
            for block in blocks
        ]
    return "\n\n".join(blocks)


_EXT_SKILL = {
    ".xlsx": "files_vn", ".xls": "files_vn", ".csv": "files_vn", ".docx": "files_vn",
    ".xml": "files_vn", ".log": "files_vn", ".jsonl": "files_vn",
    ".pdf": "ocr", ".png": "ocr", ".jpg": "ocr", ".jpeg": "ocr", ".webp": "ocr", ".gif": "ocr",
}


def detect_runtime_skills(text: str, injected: set[str] | frozenset[str] = frozenset()) -> list[str]:
    low = text.lower()
    found: list[str] = []
    for ext, skill in _EXT_SKILL.items():
        if ext in low and skill not in found:
            found.append(skill)
    if ("http://" in low or "https://" in low) and "web_api" not in found:
        found.append("web_api")
    return [k for k in SKILL_KEYS if k in found and k not in injected]
