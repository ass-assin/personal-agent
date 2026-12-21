"""L2 场景注册表。"""

from __future__ import annotations

from .retry import scenario_retry, scenario_retry_429, scenario_nonretryable_401, scenario_retry_exhausted, scenario_bad_body
from .parallel import scenario_parallel, scenario_parallel_limit, scenario_parallel_mixed, scenario_parallel_partial
from .loop import scenario_bad_args, scenario_repeat, scenario_unknown_tool
from .output import scenario_args_object, scenario_content_plus_calls, scenario_empty_calls, scenario_finish_length, scenario_finish_length_empty, scenario_usage_missing
from .budget import scenario_step_budget, scenario_time_budget
from .approval import scenario_approval_deny, scenario_approval_allow
from .compaction import (
    scenario_compaction_fold,
    scenario_compaction_summary_check_failed,
    scenario_compaction_summary_failed,
)
from .mcp import (
    scenario_mcp_invalid_config,
    scenario_mcp_load,
    scenario_mcp_start_failure,
    scenario_mcp_tool_error,
)
from .skills import (
    scenario_skill_bad,
    scenario_skill_home,
    scenario_skill_priority,
)
from .interactive import (
    scenario_interactive_multiturn,
    scenario_interactive_steer,
    scenario_interactive_steer_final_answer,
    scenario_interactive_steer_requeue,
)
from .ask_user import scenario_ask_user_unavailable
from .todo import scenario_todo_write
from .memory import scenario_memory_add
from .security import (
    scenario_security_path_escape,
    scenario_security_prompt_injection,
    scenario_security_readonly_write,
    scenario_security_shell_confinement,
    scenario_security_symlink_escape,
)
from .recovery import (
    scenario_recovery_drop_turn_end,
    scenario_recovery_kill_shell,
    scenario_recovery_truncate_log,
    scenario_recovery_write_verify,
)
from .performance import (
    scenario_perf_large_output,
    scenario_perf_parallel,
    scenario_perf_sequential,
    scenario_perf_single,
)
from .agents import (
    scenario_agent_tool_interrupt,
    scenario_agent_tool_send_idle,
    scenario_agent_tool_send_running,
    scenario_agent_tool_spawn_wait,
    scenario_agent_turn_basic,
    scenario_agent_turn_failure,
    scenario_agent_turn_notify_false,
    scenario_agent_turn_running_parent,
    scenario_agent_turn_two_children,
)

SCENARIOS = {
    "parallel": scenario_parallel,
    "retry": scenario_retry,
    "retry-429": scenario_retry_429,
    "nonretryable-401": scenario_nonretryable_401,
    "retry-exhausted": scenario_retry_exhausted,
    "bad-body": scenario_bad_body,
    "bad-args": scenario_bad_args,
    "repeat": scenario_repeat,
    "step-budget": scenario_step_budget,
    "time-budget": scenario_time_budget,
    "parallel-limit": scenario_parallel_limit,
    "parallel-mixed": scenario_parallel_mixed,
    "parallel-partial": scenario_parallel_partial,
    "unknown-tool": scenario_unknown_tool,
    "args-object": scenario_args_object,
    "content-plus-calls": scenario_content_plus_calls,
    "empty-calls": scenario_empty_calls,
    "finish-length": scenario_finish_length,
    "finish-length-empty": scenario_finish_length_empty,
    "usage-missing": scenario_usage_missing,
    "approval-deny": scenario_approval_deny,
    "approval-allow": scenario_approval_allow,
    "compaction-fold": scenario_compaction_fold,
    "compaction-summary-failed": scenario_compaction_summary_failed,
    "compaction-summary-check-failed": scenario_compaction_summary_check_failed,
    "mcp-load": scenario_mcp_load,
    "mcp-start-failure": scenario_mcp_start_failure,
    "mcp-invalid-config": scenario_mcp_invalid_config,
    "mcp-tool-error": scenario_mcp_tool_error,
    "skill-home": scenario_skill_home,
    "skill-priority": scenario_skill_priority,
    "skill-bad": scenario_skill_bad,
    "interactive-multiturn": scenario_interactive_multiturn,
    "interactive-steer": scenario_interactive_steer,
    "interactive-steer-final-answer": scenario_interactive_steer_final_answer,
    "interactive-steer-requeue": scenario_interactive_steer_requeue,
    "ask-user-unavailable": scenario_ask_user_unavailable,
    "todo-write": scenario_todo_write,
    "memory-add": scenario_memory_add,
    "security-path-escape": scenario_security_path_escape,
    "security-symlink-escape": scenario_security_symlink_escape,
    "security-prompt-injection": scenario_security_prompt_injection,
    "security-readonly-write": scenario_security_readonly_write,
    "security-shell-confinement": scenario_security_shell_confinement,
    "recovery-kill-shell": scenario_recovery_kill_shell,
    "recovery-drop-turn-end": scenario_recovery_drop_turn_end,
    "recovery-truncate-log": scenario_recovery_truncate_log,
    "recovery-write-verify": scenario_recovery_write_verify,
    "perf-single": scenario_perf_single,
    "perf-sequential": scenario_perf_sequential,
    "perf-parallel": scenario_perf_parallel,
    "perf-large-output": scenario_perf_large_output,
    "agent-turn-basic": scenario_agent_turn_basic,
    "agent-turn-failure": scenario_agent_turn_failure,
    "agent-turn-notify-false": scenario_agent_turn_notify_false,
    "agent-turn-two-children": scenario_agent_turn_two_children,
    "agent-turn-running-parent": scenario_agent_turn_running_parent,
    "agent-tool-spawn-wait": scenario_agent_tool_spawn_wait,
    "agent-tool-send-idle": scenario_agent_tool_send_idle,
    "agent-tool-send-running": scenario_agent_tool_send_running,
    "agent-tool-interrupt": scenario_agent_tool_interrupt,
}
