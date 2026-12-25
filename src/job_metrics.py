"""Shared job/trial discovery and metric helpers for `src/` analysis tools."""
from __future__ import annotations

import datetime as dt
import pathlib
import re
from typing import Any

_JSON_ERR_VAL_RE = re.compile(
    r'"errors?"\s*:(?!\s*(?:null\b|false\b|""|\[\s*\]|\{\s*\}))',
    re.IGNORECASE,
)


def parse_iso(ts: str | None) -> dt.datetime | None:
    if not ts:
        return None
    try:
        return dt.datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    except ValueError:
        return None


def iter_trial_dirs(job_dir: pathlib.Path) -> list[pathlib.Path]:
    """Return trial directories under `job_dir`, supporting both flat (`task__id`) and 1-level nested (`task/task__id`) layouts."""
    if not job_dir.is_dir():
        return []
    out: list[pathlib.Path] = []
    for entry in sorted(job_dir.iterdir()):
        if not entry.is_dir():
            continue
        if "__" in entry.name:
            out.append(entry)
            continue
        nested = [sub for sub in sorted(entry.iterdir()) if sub.is_dir() and "__" in sub.name]
        if nested:
            out.extend(nested)
        elif (entry / "agent" / "trajectory.json").is_file():
            out.append(entry)
    return out


def agent_elapsed_sec(res: dict[str, Any] | None) -> float | None:
    """Prefer `agent_execution` duration over outer Docker wall time when both timestamps exist."""
    if not isinstance(res, dict):
        return None
    ae = res.get("agent_execution")
    if isinstance(ae, dict):
        s = parse_iso(ae.get("started_at"))
        f = parse_iso(ae.get("finished_at"))
        if s and f:
            return max(0.0, (f - s).total_seconds())
    s = parse_iso(res.get("started_at"))
    f = parse_iso(res.get("finished_at"))
    if s and f:
        return max(0.0, (f - s).total_seconds())
    return None


def has_real_json_error(text: str) -> bool:
    """True when text contains a non-empty/non-null JSON `error`/`errors` payload or known Vietnamese API error."""
    if not text:
        return False
    return "Không có thao tác" in text or bool(_JSON_ERR_VAL_RE.search(text))
