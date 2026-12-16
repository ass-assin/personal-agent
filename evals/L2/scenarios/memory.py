"""L2 场景：memory。"""

from __future__ import annotations

from ..harness import calls, msg
from ..checks import *

def scenario_memory_add() -> dict:
    """长期记忆写入落到隔离的 memory/MEMORY.md，且不产生工具错误。"""
    return {
        "id": "memory-add",
        "fixture": "01-summarize",
        "prompt": "把“缓存条目必须设置过期时间”记到长期记忆，然后收尾。",
        "script": [
            calls(("memory_add", {"text": "缓存条目必须设置过期时间"})),
            msg("已记住。"),
        ],
        "expected_requests": 2,
        "checks": [
            check_tool_named("memory_add"),
            check_event_min("memory_write", 1),
            check_product("memory/MEMORY.md"),
            check_no_tool_errors,
            check_final_answer,
            check_turn_end("completed"),
            check_exit_zero,
        ],
    }
