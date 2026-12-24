"""Backward-compatible re-export facade pointing to `vnpt_agent.helper`."""
from __future__ import annotations

from .helper.container_kit import VNPT_KIT_PY
from .helper.inspectors import (
    build_docx_inspect_py,
    build_excel_inspect_py,
    build_text_query_py,
    build_text_read_py,
    can_spawn_job,
    format_job_notifications,
    parse_resource_probe,
)

__all__ = [
    "VNPT_KIT_PY",
    "build_docx_inspect_py",
    "build_excel_inspect_py",
    "build_text_query_py",
    "build_text_read_py",
    "can_spawn_job",
    "format_job_notifications",
    "parse_resource_probe",
]
