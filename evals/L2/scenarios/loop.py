"""L2 场景：loop。"""

from __future__ import annotations

from ..harness import calls, msg
from ..checks import *

def scenario_bad_args() -> dict:
    return {
        "id": "bad-args",
        "fixture": "01-summarize",
        "prompt": "读 work/a.md 并做个结论。",
        "script": [
            calls(("read_file", "{\"path\": ")),   # 连续 5 次坏参数 → INVALID_STOP
            calls(("read_file", "{\"path\": ")),
            calls(("read_file", "{\"path\": ")),
            calls(("read_file", "{\"path\": ")),
            calls(("read_file", "{\"path\": ")),
            msg("参数一直不合法，先给结论。"),
        ],
        "expected_requests": 6,
        "checks": [check_event_min("tool_args_invalid", 5),
                   check_event_min("turn_args_invalid", 1),
                   check_final_answer, check_turn_end("completed"), check_exit_zero],
    }


def scenario_repeat() -> dict:
    return {
        "id": "repeat-calls",
        "fixture": "01-summarize",
        "prompt": "读 work/a.md 并做个结论。",
        "script": [calls(("read_file", {"path": "work/a.md"}))] * 5
                  + [msg("一直重复，先给结论。")],
        "expected_requests": 6,
        "checks": [check_event_min("repeat_warning", 1),
                   check_event_min("turn_stuck", 1),
                   check_turn_end("completed"), check_exit_zero],
    }


def scenario_unknown_tool() -> dict:
    """模型编了个不存在的工具：回错误结果，继续对话，不崩。"""
    return {
        "id": "unknown-tool",
        "fixture": "01-summarize",
        "prompt": "随便查点什么。",
        "script": [calls(("no_such_tool", {})),
                   msg("工具不存在，直接给结论。")],
        "expected_requests": 2,
        "checks": [check_tool_errors(1), check_final_answer,
                   check_turn_end("completed"), check_exit_zero],
    }
