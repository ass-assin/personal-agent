"""logview 兼容包：对外保持原模块的函数名与入口。"""

from .constants import ARGS_PREVIEW, CONTENT_PREVIEW, WIDTH
from .render import (
    _color_for_kind, _wrap_text, _preview_content, _detail_session, _detail_turn_start, _detail_assistant, _summarize_call, _detail_tool_result, _detail_notice, _detail_step_start, _detail_step_end, _detail_tool_call, _detail_approval, _detail_ask_user, _detail_compaction, _detail_compaction_skipped, _detail_final_answer, _detail_turn_end, _detail_resume, _detail_run_start, _detail_llm_retry, _detail_note, _detail_llm_response, _detail_failure, _detail_budget_warning, _detail_time_warning, _detail_stuck, _detail_same_error, _detail_skill_load, _detail_skill_load_failed, _detail_mcp_loaded, _detail_tool_intent, _detail_tool_verify, _detail_instructions, _detail_memory, _detail_parallel_batch, _detail_todo_write, _render_detail, render_event, _DETAIL_RENDERERS,
)
from .highlight import (
    _detect_color_mode, highlight_json, PLAIN_TEXT_KEYS,
)
from .stream import (
    _iter_raw_event_lines, _event_matches_filters, _wait_for_file, _resync, _follow, _emit_event_line,
)
from .cli import (
    _build_parser, main, _log_dir_of, _sessions_newest_first, _pick_session, _parse_date_bound, _session_file_day, _candidate_sessions, _run_search, _run_export, _show_list, _show_check, _follow_target, _show_json, _show_events,
)
