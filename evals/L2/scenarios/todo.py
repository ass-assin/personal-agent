"""L2 场景：todo。"""

from __future__ import annotations

from ..harness import calls, msg
from ..checks import *

def scenario_todo_write() -> dict:
    """待办写入 → 下一轮上下文注入 → 更新状态，循环结束仍保留审计。"""
    return {
        "id": "todo-write",
        "fixture": "01-summarize",
        "prompt": "记录待办，读取 work/a.md，再把待办标记完成。",
        "script": [
            calls(("todo_write", {"items": [
                {"content": "读取 work/a.md", "status": "in_progress"},
            ]})),
            calls(("read_file", {"path": "work/a.md"})),
            calls(("todo_write", {"items": [
                {"content": "读取 work/a.md", "status": "completed"},
            ]})),
            msg("已读取 work/a.md。"),
        ],
        "expected_requests": 4,
        "checks": [
            check_tool_named("todo_write", 2),
            check_event_min("todo/write", 2),
            check_payload_contains("[~] 1. 读取 work/a.md"),
            check_payload_contains("[x] 1. 读取 work/a.md"),
            check_no_tool_errors,
            check_final_answer,
            check_turn_end("completed"),
            check_exit_zero,
        ],
    }
