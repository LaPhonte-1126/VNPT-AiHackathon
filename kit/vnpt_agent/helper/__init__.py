"""Modular helper package for the VNPT Track 2 agent harness."""
from __future__ import annotations

from .compaction import *  # noqa: F403
from .compaction import (
    _build_windowed_messages,
    _compact_messages,
    _compact_tool_output,
    _copy_message_shallow,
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
    _result_gist,
    _timeout_hint,
    count_2xx_writes,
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
from .context_manager import (
    TARGET_PROMPT_TOKENS,
    ContextBudget,
    compact_with_budget,
    extract_error_signatures,
    format_typed_receipt,
    record_recent_error_sigs,
)
from .controller import (
    ProgressTracker,
    StepLatencyTracker,
    is_uncertain_ocr,
    model_bucket,
    normalize_exec_obs_for_hash,
    select_turn_decision,
    select_turn_model,
)
from .gui_driver import (
    _GUI_KEY_ALIASES,
    _NAV_KEYS,
    _X11_KEY_ALIASES,
    _coord_int,
    _count_gui_row_band_hits,
    _update_single_gui_streak,
    _extract_key_tokens,
    _extract_last_click_xy,
    _gui_action_kind,
    _gui_seq_ends_with_clear_or_find,
    _gui_seq_has_reload,
    _gui_seq_has_save,
    _gui_seq_is_submit_like,
    _gui_type_needs_clear_hint,
    _is_gui_mutating_seq,
    _is_only_scroll_gui_call,
    _normalize_keys_arg,
    _normalize_x11_key,
    _parse_actions_arg,
    _resolve_gui_trace_dir,
    _safe_float,
    _save_gui_trace,
    _should_soft_block_reload,
    _strip_redundant_screenshots,
    _count_effective_gui_actions,
    _batch_has_blind_select_submit,
    coerce_gui_actions,
    find_blocked_gui_key_hits,
    has_gui_text_input,
    is_gui_click_mutation_candidate,
    is_gui_submit_like,
    parse_blocked_gui_keys,
)
from .runtime import (
    ActionLog,
    ActionRecord,
    OutputReport,
    budget_zone,
    finalize_threshold_sec,
    format_budget_line,
    is_output_path,
    parse_output_report,
)
from .verifier import (
    RED_TEAM_SYSTEM_PROMPT,
    build_verifier_messages,
    detect_surface_type,
    parse_verifier_verdict,
    should_run_red_team,
)
from .verifier_exec import (
    build_checklist_audit_summary,
    build_full_output_audit_py,
    format_audit_for_verifier,
)
from .vision import extract_vision_batch
from .vn_encoding import (
    auto_decode_vn,
    detect_vn_encoding,
    match_vn_entity,
    strip_vn_accents,
    tcvn3_to_unicode,
    vni_to_unicode,
)
from .workspace import WorkspaceIndex


def __getattr__(name: str):
    """Keep stale callers callable after the idempotency guard was removed."""
    if name == "check_exec_python_idempotency":
        return lambda code, succeeded_write_hashes, warned_hashes: ("", None)
    raise AttributeError(name)
