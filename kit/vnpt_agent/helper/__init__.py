"""Modular helper package for the VNPT Track 2 agent harness."""
from __future__ import annotations

from .compaction import *  # noqa: F403
from .compaction import (
    _build_windowed_messages,
    _compact_messages,
    _compact_tool_output,
    _copy_message_shallow,
    _detect_image_mime,
    _estimate_chars,
    _head_tail,
    _is_soft_api_error,
    _pick_models,
    _shrink_tool_call_args,
    _strip_last_image,
    _truncate,
)
from .config import *  # noqa: F403
from .container_kit import VNPT_KIT_PY
from .guards import *  # noqa: F403
from .guards import (
    _attach_index_block,
    _check_bash_guards,
    _check_python_guards,
    _checkpoint_prompt,
    _error_hint,
    _extract_pdf_paths,
    _format_transcript_entry,
    _is_protected_path,
    _is_soft_html_or_api_error,
    _is_truncated_v4,
    _mutation_fingerprint,
    _mutation_fingerprint_v4,
    _result_gist,
    _select_route_v3,
    _should_block_pdf_retry,
    _timeout_hint,
    format_mutation_receipts,
)
from .inspectors import (
    build_docx_inspect_py,
    build_excel_inspect_py,
    build_grid_overlay_py,
    build_text_query_py,
    build_text_read_py,
    can_spawn_job,
    format_job_notifications,
    parse_resource_probe,
)
from .png_grid import (
    HISTORY_MAX,
    ROI_RADIUS,
    THUMB_H,
    THUMB_W,
    TILE_COLS,
    TILE_ROWS,
    check_batch_surprise,
    classify_screen_change,
    compute_dhash64,
    compute_frame_diff_pct,
    compute_roi_changed,
    compute_roi_diff_pct,
    compute_roi_stats,
    compute_screen_metrics,
    crop_png_region,
    extract_click_roi,
    hamming_distance,
    overlay_data_url_grid,
    overlay_png_grid,
    stitch_scroll_frames,
)
from .skills import (
    SKILLS,
    match_runtime_skill_hint,
    needs_visual_detail,
    render_skill_block,
    select_skills,
)
from .probe import *  # noqa: F403
from .probe import (
    _cap_timeout,
    _check_py_syntax,
    _extract_expected_outputs,
    _extract_probe_files,
    _extract_probe_hosts,
    _extract_probe_schema,
    _extract_probe_surfaces,
    _format_env_probe,
    _safe_int,
    extract_probe_dossier,
    extract_probe_images,
)
from .runtime import (
    ActionLog,
    ActionRecord,
    OutputReport,
    StallDetector,
    budget_zone,
    finalize_threshold_sec,
    format_budget_line,
    parse_output_report,
)
from .verifier import (
    RED_TEAM_SYSTEM_PROMPT,
    build_verifier_messages,
    detect_surface_type,
    parse_verifier_verdict,
    should_run_red_team,
)
from .workspace import WorkspaceIndex
