"""L2 场景：交互模式下的多轮对话。"""

from __future__ import annotations

from ..checks import *
from ..harness import calls, msg


def scenario_interactive_multiturn() -> dict:
    """两条用户消息走同一个 REPL，第二轮模型要看见第一轮的问答。"""
    return {
        "id": "interactive-multiturn",
        "fixture": "01-summarize",
        "interactive": [
            "记住一句话：缓存条目必须设置过期时间。",
            "再读一下 work/a.md，然后确认你记得第一轮。",
            "/exit",
        ],
        "script": [
            msg("TURN_ONE_ANSWER 第一轮记住了。"),
            calls(("read_file", {"path": "work/a.md"})),
            msg("TURN_TWO_ANSWER 已读完文件，也记得第一轮。"),
        ],
        "expected_requests": 3,
        "checks": [
            check_event_min("user", 2),
            check_event_exact("turn/end", 2),
            check_tool_named("read_file"),
            check_payload_contains("TURN_ONE_ANSWER"),
            check_payload_contains("缓存条目必须设置过期时间"),
            check_final_contains("TURN_TWO_ANSWER"),
            check_stdout_contains("交互模式"),
            check_turn_end("completed"),
            check_exit_zero,
        ],
    }
