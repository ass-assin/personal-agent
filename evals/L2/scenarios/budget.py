"""L2 场景：budget。"""

from __future__ import annotations

from ..harness import calls, msg
from ..checks import *

def scenario_step_budget() -> dict:
    """步数预算用尽：必须提醒、记录原因，并让模型体面收口。"""
    return {
        "id": "step-budget",
        "fixture": "01-summarize",
        "prompt": "读两份材料，然后给结论。",
        "max_steps": 2,
        "script": [calls(("read_file", {"path": "work/a.md"})),
                   calls(("read_file", {"path": "work/b.md"})),
                   msg("步数到上限，先给出已读到的结论。")],
        "expected_requests": 3,
        "checks": [check_event_min("budget_warning", 1),
                   check_event_min("step_budget_exhausted", 1),
                   check_steps_at_most(2),
                   check_no_tool_call_after("step_budget_exhausted"),
                   check_final_answer, check_turn_end("completed"), check_exit_zero],
    }


def scenario_time_budget() -> dict:
    """墙钟用尽：超时后按收口流程问一次，不能直接把进程挂死。"""
    return {
        "id": "time-budget",
        "fixture": "01-summarize",
        "prompt": "跑一个慢命令，然后给结论。",
        "max_steps": 4,
        "args": ["--max-seconds", "2"],
        "script": [calls(("run_shell", {"command": "sleep 3"})),
                   msg("时间到上限，先给结论。")],
        "expected_requests": 2,
        "checks": [check_event_min("turn_timeout", 1),
                   check_duration_at_most(8),
                   check_no_tool_call_after("turn_timeout"),
                   check_final_answer, check_turn_end("completed"), check_exit_zero],
    }
