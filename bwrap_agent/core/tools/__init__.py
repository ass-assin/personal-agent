"""工具包统一导出入口。

实现按功能拆分在多个子模块中；本模块保留原先 ``core.tools`` 的公开/历史访问面，
让现有调用方与测试无需改动导入路径。
"""

from __future__ import annotations

from ..isolation import escalation, sandbox
from ..runtime import jobs as jobs_mod, schema, spill, web
from ..runtime.atomic import write_bytes_atomically
from ..interaction.ask_user import (
    AskOption, AskRequest, AskResult, AskUserHandler, prompt_user,
    MAX_DESCRIPTION_CHARS, MAX_LABEL_CHARS, MAX_OPTIONS, MAX_QUESTION_CHARS,
    MIN_OPTIONS,
)
from ..isolation.policy import Denial, Policy
from ..runtime.tool_pipeline import (
    ARGUMENT_ERROR_METADATA, ToolCall, ToolPipeline, ToolResult, ToolText,
)
from ... import config, skills as skills_mod
from ...memory.store import MemoryStore

from .constants import (
    GLOB_INLINE_CHARS, GLOB_LIMIT, GREP_COLLECT, GREP_PREFIX_BYTES,
    GREP_INLINE_CHARS, GREP_LIMIT, READ_LIMIT_DEFAULT, READ_LIMIT_MAX,
    READ_LINE_MAX, READ_MAX_BYTES, SKIP_DIRS, TODO_MAX_CHARS,
    TODO_MAX_ITEMS, TODO_STATUSES, WRITE_LIMIT,
)
from .specs import _RAW_SPECS, _SPECS_BY_NAME
from .paths import (
    _PATH_ARGUMENTS, _brace_alts, _component_regex,
    _denial_text_for_path, _format_size, _glob_matches, _glob_regex,
    _iter_searchable_files, _segments_regex, _target_path_of_call,
)
from .file_tools import (
    _Matches, _Window, _collect_matches, _drain_line, _read_tail,
    _read_window, _shown_line, _take_lines, edit_file, glob, grep,
    read_file, write_file,
)
from .job_tools import _job_ids, _render_jobs, job_kill, job_poll, job_start
from .agent_tools import (
    interrupt_agent, list_agents, send_message, spawn_agent, structured_output,
    wait_agent,
)
from .session_tools import (
    ask_user, memory_add, render_todos, skill_load, todo_write,
)
from .schedule_tools import (
    schedule_create, schedule_edit, schedule_list, schedule_view,
)
from .shell_tools import run_shell
from .web_tools import web_fetch, web_search
from .runtime import (
    TOOL_DEPENDENCIES, ToolRuntime, _DEPENDENCY_RESOLVERS,
    _resolve_agent_id_dependency, _resolve_agents_dependency,
    _resolve_ask_handler_dependency, _resolve_jobs_dependency,
    _resolve_output_capture_dependency, _resolve_scope_dependency,
    _resolve_session_dependency,
    _resolve_scheduler_dependency,
    _resolve_shell_jobs_dependency,
    _resolve_skills_dependency, _resolve_state_dependency,
    _resolve_tool_dependencies,
)
from .validation import _schema_error_text, _signature_error_text
from .registry import (
    TOOL_PERMISSIONS, TOOL_REGISTRY, TOOL_SPECS, ReadOnlyTool, Tool,
    ToolScope, _register_tool, guidance_for_scope,
    register_tool, specs_for_granted, specs_for_scope, unregister_tool,
)
from .authorization import (
    _Decision, _authorize_tool_call, _denied_text, _no_denial_decision,
    _path_denial_of_call, _request_escalation, _shell_subject,
    may_run_concurrently,
)
from .pipeline import (
    TOOL_PIPELINE, AuthorizeToolMiddleware, SpillToolResultMiddleware,
    ValidateToolMiddleware, _call_implementation, _execute_tool_call,
    build_tool_pipeline, run_tool,
)
