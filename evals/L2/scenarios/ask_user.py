"""L2 场景：ask_user。"""

from __future__ import annotations

from ..harness import calls, msg
from ..checks import *

def scenario_ask_user_unavailable() -> dict:
    """非交互回放中提问不可用：记录审计事件、把原因回给模型并继续收口。"""
    return {
        "id": "ask-user-unavailable",
        "fixture": "01-summarize",
        "prompt": "先向我确认方案 A 还是 B，再收尾。",
        "script": [
            calls(("ask_user", {
                "question": "选择方案 A 还是 B？",
                "options": [
                    {"label": "A", "description": "方案 A"},
                    {"label": "B", "description": "方案 B"},
                ],
            })),
            msg("当前非交互环境无法提问，请确认方案 A 或 B 后继续。"),
        ],
        "expected_requests": 2,
        "checks": [
            check_tool_named("ask_user"),
            check_event_min("ask_user/asked", 1),
            check_event_exact("ask_user/answered", 1),
            check_event_value("ask_user/answered", "status", "unavailable"),
            check_event_value("ask_user/answered", "reason", "非交互环境"),
            check_tool_result_contains("ask_user", "ask_user 不可用", ok=False),
            check_tool_errors(1),
            check_final_contains("请确认"),
            check_turn_end("completed"),
            check_exit_zero,
        ],
    }
